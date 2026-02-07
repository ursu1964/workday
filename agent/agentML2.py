from __future__ import annotations

import os
import sys
import inspect
import traceback
from dataclasses import dataclass
from typing import Optional, Dict, Any, List
from pathlib import Path

# --- Env ---
from dotenv import load_dotenv

# --- Data/ML ---
import pandas as pd

# NOTE: sklearn is best supported on Python 3.11. On Python 3.13 (Windows),
# wheels may be unavailable as of 2026; consider using 3.11 for ML parts.
from sklearn.model_selection import train_test_split
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, f1_score, r2_score, mean_squared_error
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
import joblib

# --- Agent / Tools ---
from langchain.tools import tool
from langchain.agents import create_agent
from langgraph.checkpoint.memory import InMemorySaver
from langchain_openai import ChatOpenAI, AzureChatOpenAI


# =============================================================================
# 0) Utilities: script dir + env loading (works in scripts & notebooks)
# =============================================================================

def get_script_dir() -> Path:
    """Return directory of the running script, or cwd in notebooks/Colab."""
    try:
        return Path(__file__).resolve().parent
    except NameError:
        # __file__ is undefined in notebooks/Colab
        return Path.cwd()


def load_and_validate_env() -> None:
    """
    Load .env from current working directory and script directory (if different),
    validate OPENAI / Azure OpenAI credentials, and print a masked key for diag.
    """
    # Load in this order (later does NOT override earlier; we want the first found)
    load_dotenv(override=False)  # cwd
    script_dir = get_script_dir()
    env_file = script_dir / ".env"
    if env_file.exists():
        load_dotenv(dotenv_path=env_file, override=False)

    # Support either OpenAI or Azure OpenAI
    openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    azure_endpoint = (os.environ.get("AZURE_OPENAI_ENDPOINT") or "").strip()
    azure_key = (os.environ.get("AZURE_OPENAI_API_KEY") or "").strip()

    if not openai_key and not (azure_endpoint and azure_key):
        raise RuntimeError(
            "No LLM credentials found.\n"
            "- For OpenAI: set OPENAI_API_KEY in .env\n"
            "- Or for Azure OpenAI: set AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT, and AZURE_OPENAI_DEPLOYMENT"
        )

    # Basic hygiene checks for OpenAI key format (if present)
    if openai_key:
        if openai_key.endswith(">"):
            raise RuntimeError(
                "OPENAI_API_KEY ends with '>' (likely copied with a prompt char). Remove the trailing '>'."
            )
        if openai_key.startswith(("'", '"')) or openai_key.endswith(("'", '"')):
            raise RuntimeError(
                "OPENAI_API_KEY includes quotes. Use: OPENAI_API_KEY=sk-... (no quotes)."
            )
        masked = openai_key[:4] + "..." + openai_key[-4:] if len(openai_key) >= 8 else "***"
        print(f"[debug] OPENAI_API_KEY detected: {masked}")
    elif azure_key:
        masked = azure_key[:4] + "..." + azure_key[-4:] if len(azure_key) >= 8 else "***"
        print(f"[debug] AZURE_OPENAI_API_KEY detected: {masked}")
        print(f"[debug] AZURE_OPENAI_ENDPOINT: {azure_endpoint}")


# =============================================================================
# 1) Workspace (session state)
# =============================================================================

@dataclass
class Workspace:
    df: Optional[pd.DataFrame] = None
    target: Optional[str] = None
    problem_type: Optional[str] = None  # "classification" | "regression"
    pipeline: Optional[Pipeline] = None
    last_metrics: Dict[str, Any] = None


WS = Workspace(last_metrics={})


# =============================================================================
# 2) ML helpers (pure Python; can be used by tools and offline commands)
# =============================================================================

def _infer_problem_type(y: pd.Series) -> str:
    # Heuristic: small distinct numeric values -> classification, else regression
    if pd.api.types.is_numeric_dtype(y):
        return "classification" if y.nunique(dropna=True) <= 20 else "regression"
    return "classification"


def _build_preprocessor(X: pd.DataFrame) -> ColumnTransformer:
    num_cols = [c for c in X.columns if pd.api.types.is_numeric_dtype(X[c])]
    cat_cols = [c for c in X.columns if c not in num_cols]

    num_pipe = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
        ]
    )
    cat_pipe = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="most_frequent")),
            ("onehot", OneHotEncoder(handle_unknown="ignore")),
        ]
    )

    return ColumnTransformer(
        transformers=[
            ("num", num_pipe, num_cols),
            ("cat", cat_pipe, cat_cols),
        ],
        remainder="drop",
    )


# =============================================================================
# 3) Tool implementations (plain functions) + Tool wrappers for the agent
#    We keep plain functions so we can call them OFFLINE without the LLM.
# =============================================================================

def load_csv_impl(path: str) -> str:
    apath = Path(path).resolve()
    if not apath.exists():
        return f"[error] File not found: {apath}"
    df = pd.read_csv(apath)
    WS.df = df
    WS.target = None
    WS.problem_type = None
    WS.pipeline = None
    WS.last_metrics = {}
    return f"[ok] Loaded {apath}. Shape={df.shape}. Columns={list(df.columns)}"


def set_target_impl(column: str) -> str:
    if WS.df is None:
        return "No dataset loaded. Use: load <path> first."
    if column not in WS.df.columns:
        return f"[error] Column '{column}' not found. Available: {list(WS.df.columns)}"
    WS.target = column
    WS.problem_type = _infer_problem_type(WS.df[column])
    return f"[ok] target='{column}'. inferred problem_type={WS.problem_type}"


def profile_data_impl() -> str:
    if WS.df is None:
        return "No dataset loaded. Use: load <path> first."
    df = WS.df
    missing_total = int(df.isna().sum().sum())
    dtypes = df.dtypes.astype(str).to_dict()
    return (
        f"rows={df.shape[0]} cols={df.shape[1]} missing_total={missing_total}\n"
        f"dtypes={dtypes}"
    )


def train_baseline_impl(test_size: float = 0.2, random_state: int = 42) -> str:
    if WS.df is None or WS.target is None:
        return "Load data and set target first (load, set target)."

    df = WS.df
    target = WS.target
    problem_type = WS.problem_type or _infer_problem_type(df[target])

    X = df.drop(columns=[target])
    y = df[target]

    X_train, X_test, y_train, y_test = train_test_split(
        X,
        y,
        test_size=test_size,
        random_state=random_state,
        stratify=y if problem_type == "classification" and y.nunique() > 1 else None,
    )

    pre = _build_preprocessor(X)

    if problem_type == "classification":
        candidates = {
            "logreg": LogisticRegression(max_iter=2000),
            "rf": RandomForestClassifier(n_estimators=300, random_state=random_state),
        }
        best_name, best_pipe, best_score = None, None, -1.0

        for name, model in candidates.items():
            pipe = Pipeline([("pre", pre), ("model", model)])
            pipe.fit(X_train, y_train)
            pred = pipe.predict(X_test)
            score = f1_score(y_test, pred, average="weighted", zero_division=0)
            if score > best_score:
                best_score = score
                best_name, best_pipe = name, pipe

        pred = best_pipe.predict(X_test)
        metrics = {
            "chosen_model": best_name,
            "accuracy": float(accuracy_score(y_test, pred)),
            "f1_weighted": float(f1_score(y_test, pred, average="weighted", zero_division=0)),
        }

    else:
        candidates = {
            "ridge": Ridge(),
            "rf": RandomForestRegressor(n_estimators=400, random_state=random_state),
        }
        best_name, best_pipe, best_score = None, None, -1e18

        for name, model in candidates.items():
            pipe = Pipeline([("pre", pre), ("model", model)])
            pipe.fit(X_train, y_train)
            pred = pipe.predict(X_test)
            score = r2_score(y_test, pred)
            if score > best_score:
                best_score = score
                best_name, best_pipe = name, pipe

        pred = best_pipe.predict(X_test)
        metrics = {
            "chosen_model": best_name,
            "r2": float(r2_score(y_test, pred)),
            "rmse": float(mean_squared_error(y_test, pred, squared=False)),
        }

    WS.pipeline = best_pipe
    WS.last_metrics = metrics
    WS.problem_type = problem_type

    return (
        f"[ok] trained. problem_type={problem_type}. "
        f"preprocess: impute+scale numerics, impute+onehot categoricals. "
        f"metrics={metrics}"
    )


def save_model_impl(path: str) -> str:
    if WS.pipeline is None:
        return "No trained model. Run: train baseline"
    apath = Path(path).resolve()
    bundle = {
        "pipeline": WS.pipeline,
        "target": WS.target,
        "problem_type": WS.problem_type,
        "metrics": WS.last_metrics,
    }
    joblib.dump(bundle, apath)
    return f"[ok] model saved to {apath}"


# --- Tool wrappers (for the agent) ---
@tool
def load_csv(path: str) -> str:
    """Load a CSV file into the agent workspace. Returns shape and columns."""
    return load_csv_impl(path)

@tool
def set_target(column: str) -> str:
    """Set the target column for supervised learning."""
    return set_target_impl(column)

@tool
def profile_data() -> str:
    """Return basic dataset profile (rows, cols, missing values, dtypes)."""
    return profile_data_impl()

@tool
def train_baseline(test_size: float = 0.2, random_state: int = 42) -> str:
    """
    Train a baseline model and store it in workspace.
    Classification: LogisticRegression vs RandomForestClassifier (optimize weighted F1)
    Regression: Ridge vs RandomForestRegressor (optimize R2)
    """
    return train_baseline_impl(test_size=test_size, random_state=random_state)

@tool
def save_model(path: str) -> str:
    """Save the trained pipeline + metadata as a joblib bundle."""
    return save_model_impl(path)


TOOLS = [load_csv, set_target, profile_data, train_baseline, save_model]


SYSTEM_PROMPT = """You are an expert machine-learning assistant.
You collaborate interactively: ask brief clarifying questions only when necessary, otherwise propose a concrete plan.
When the user asks you to train/evaluate, prefer calling tools.
Always explain:
- what problem type you inferred (classification/regression),
- what preprocessing you applied,
- what metric you optimized,
- what to do next to improve (feature engineering, CV, tuning, leakage checks).
If you are uncertain, state assumptions explicitly.
"""


# =============================================================================
# 4) LLM builder: OpenAI or Azure OpenAI with timeouts/retries
# =============================================================================

def build_llm():
    # Azure OpenAI if endpoint is set; else OpenAI
    azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
    if azure_endpoint:
        deployment = os.environ["AZURE_OPENAI_DEPLOYMENT"]
        api_key = os.environ["AZURE_OPENAI_API_KEY"]
        api_version = os.getenv("AZURE_OPENAI_API_VERSION", "2024-06-01")
        return AzureChatOpenAI(
            azure_deployment=deployment,
            api_key=api_key,
            azure_endpoint=azure_endpoint,
            api_version=api_version,
            temperature=0.2,
            timeout=30,
            max_retries=3,
        )
    else:
        model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        return ChatOpenAI(
            model=model,
            temperature=0.2,
            timeout=30,
            max_retries=3,
        )


# =============================================================================
# 5) Agent factory: compatible with varying create_agent signatures
# =============================================================================

def make_agent(model, checkpointer: InMemorySaver):
    sig = inspect.signature(create_agent)
    params = sig.parameters

    kwargs = {"model": model, "tools": TOOLS}

    if "checkpointer" in params:
        kwargs["checkpointer"] = checkpointer

    if "prompt" in params:
        kwargs["prompt"] = SYSTEM_PROMPT
        mode = "prompt"
    elif "state_modifier" in params:
        kwargs["state_modifier"] = SYSTEM_PROMPT
        mode = "state_modifier"
    elif "system_prompt" in params:
        kwargs["system_prompt"] = SYSTEM_PROMPT
        mode = "system_prompt"
    else:
        mode = "runtime_system_message"  # inject system at runtime

    agent = create_agent(**kwargs)
    print(f"[debug] create_agent configured using: {mode}")
    return agent, mode


# =============================================================================
# 6) Offline command router (no LLM)
# =============================================================================

def route_command(user_in: str) -> Optional[str]:
    """
    Return a printable string if handled offline, else None to let the agent handle it.
    """
    s = user_in.strip()
    if not s:
        return ""

    toks = s.split()
    cmd = toks[0].lower()

    if cmd in {"help", "commands"}:
        return (
            "Offline commands:\n"
            "  load <path>          - load CSV\n"
            "  profile              - quick profile\n"
            "  set target <col>     - set target column\n"
            "  train baseline       - train a baseline model\n"
            "  save model <path>    - save joblib bundle\n"
            "Tip: other requests go to the LLM agent if online."
        )

    if cmd == "load" and len(toks) >= 2:
        path = s.split(None, 1)[1]
        return load_csv_impl(path)

    if cmd == "profile" or s.lower() == "profile the dataset":
        return profile_data_impl()

    if cmd == "set" and len(toks) >= 3 and toks[1].lower() == "target":
        return set_target_impl(s.split(None, 2)[2])

    if cmd == "train" and len(toks) >= 2 and toks[1].lower() == "baseline":
        return train_baseline_impl()

    if cmd == "save" and len(toks) >= 3 and toks[1].lower() == "model":
        return save_model_impl(s.split(None, 2)[2])

    return None


# =============================================================================
# 7) Main loop
# =============================================================================

def main() -> None:
    load_and_validate_env()

    # Build LLM; if it fails, continue in OFFLINE mode
    llm = None
    try:
        llm = build_llm()
    except Exception as e:
        print("⚠️  LLM unavailable, starting in OFFLINE mode:", repr(e))

    checkpointer = InMemorySaver()
    agent, mode = (None, "offline")
    if llm is not None:
        try:
            agent, mode = make_agent(llm, checkpointer)
        except Exception as e:
            print("⚠️  Agent build failed, continuing OFFLINE:", repr(e))
            agent, mode = (None, "offline")

    thread_id = "ml-chat-1"

    print("\nML Expert Agent — type 'exit' to quit.\n")
    print("Examples:")
    print("  load ./data.csv")
    print("  profile the dataset")
    print("  set target churn")
    print("  train a baseline model")
    print("  save the model to ./model.joblib\n")

    while True:
        try:
            user = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break

        if not user:
            continue
        if user.lower() in {"exit", "quit"}:
            break

        # 1) Try offline/local first
        offline_resp = route_command(user)
        if offline_resp is not None:
            print(f"agent> {offline_resp}\n")
            continue

        # 2) Otherwise, if agent is available, call it
        if agent is None:
            print("agent> [offline] LLM unavailable; use offline commands (type 'help').\n")
            continue

        # Inject system message at runtime when needed
        if mode == "runtime_system_message":
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ]
        else:
            messages = [{"role": "user", "content": user}]

        try:
            result = agent.invoke(
                {"messages": messages},
                {"configurable": {"thread_id": thread_id}},
            )
            last_msg = result["messages"][-1]
            content = getattr(last_msg, "content", str(last_msg))
            print(f"agent> {content}\n")
        except Exception as e:
            print("❌ Agent LLM call failed:", repr(e))
            traceback.print_exc()
            print(f"agent> [fatal] {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[fatal] {e}", file=sys.stderr)
        sys.exit(1)