from __future__ import annotations

import os
import sys
import inspect
import traceback
from dataclasses import dataclass
from typing import Optional, Dict, Any, List
from pathlib import Path

from dotenv import load_dotenv

import pandas as pd
from sklearn.model_selection import train_test_split, cross_val_score
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.impute import SimpleImputer
from sklearn.metrics import (
    accuracy_score, precision_score, recall_score, f1_score,
    r2_score, mean_squared_error, mean_absolute_error,
    confusion_matrix, classification_report,
)
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
import joblib

from langchain.tools import tool
from langchain.agents import create_agent
from langgraph.checkpoint.memory import InMemorySaver
from langchain_openai import ChatOpenAI  # If you use Azure, we can add AzureChatOpenAI


# =============================================================================
# Env + Utilities
# =============================================================================

def get_script_dir() -> Path:
    """Return the script's directory, or current working directory in notebooks."""
    try:
        return Path(__file__).resolve().parent
    except NameError:
        return Path.cwd()


def load_and_validate_env() -> None:
    """
    Load .env from CWD and script folder;
    validate OpenAI creds (or allow Azure if you switch builder).
    """
    load_dotenv(override=False)  # CWD first
    script_dir = get_script_dir()
    env_file = script_dir / ".env"
    if env_file.exists():
        load_dotenv(dotenv_path=env_file, override=False)

    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        # If you want to support Azure OpenAI, add validation here.
        raise RuntimeError(
            "OPENAI_API_KEY not found.\n"
            "Fix: add OPENAI_API_KEY=... to .env (same folder as script) or export it."
        )
    if key.endswith(">"):
        raise RuntimeError(
            "OPENAI_API_KEY ends with '>' (likely pasted with a prompt symbol). Remove the trailing '>'."
        )
    if key.startswith(("'", '"')) or key.endswith(("'", '"')):
        raise RuntimeError(
            "OPENAI_API_KEY appears to include quotes. Use OPENAI_API_KEY=sk-... with no quotes."
        )

    masked = key[:4] + "..." + key[-4:] if len(key) >= 8 else "***"
    print(f"[debug] OPENAI_API_KEY detected: {masked}")


# =============================================================================
# Workspace (session state)
# =============================================================================

@dataclass
class Workspace:
    df: Optional[pd.DataFrame] = None
    target: Optional[str] = None
    problem_type: Optional[str] = None  # "classification" | "regression"
    pipeline: Optional[Pipeline] = None
    last_metrics: Dict[str, Any] = None
    # store hold-out for consistent eval
    X_test: Optional[pd.DataFrame] = None
    y_test: Optional[pd.Series] = None

WS = Workspace(last_metrics={})


# =============================================================================
# Helpers
# =============================================================================

def _infer_problem_type(y: pd.Series) -> str:
    if pd.api.types.is_numeric_dtype(y):
        # small number of unique numeric labels -> likely classification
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


def _drop_id_like(df: pd.DataFrame) -> List[str]:
    """Find and return ID-like columns (e.g., id, *_id, customer_id)."""
    candidates: List[str] = []
    for c in df.columns:
        lc = str(c).lower()
        if lc == "id" or lc.endswith("_id") or "customer_id" in lc:
            candidates.append(c)
    return candidates


def _coerce_numeric_inplace(df: pd.DataFrame, min_ratio: float = 0.8) -> None:
    """
    Try converting object columns to numeric if at least `min_ratio`
    values can become non-null numbers after conversion.
    """
    for c in df.columns:
        if pd.api.types.is_object_dtype(df[c]):
            ser = df[c].astype(str).str.strip()
            converted = pd.to_numeric(ser, errors="coerce")
            ratio_non_null = converted.notna().mean()
            if ratio_non_null >= min_ratio:
                df[c] = converted


# =============================================================================
# Core (offline) implementations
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
    WS.X_test = None
    WS.y_test = None
    return f"[ok] Loaded {apath}. Shape={df.shape}. Columns={list(df.columns)}"


def set_target_impl(column: str) -> str:
    if WS.df is None:
        return "No dataset loaded. Use: load <path> first."
    if column not in WS.df.columns:
        return f"[error] Column '{column}' not found. Available: {list(WS.df.columns)}"
    WS.target = column
    WS.problem_type = _infer_problem_type(WS.df[column])
    return f"[ok] target='{column}'. problem_type={WS.problem_type}"


def profile_data_impl() -> str:
    if WS.df is None:
        return "No dataset loaded. Use: load <path> first."
    df = WS.df
    missing_total = int(df.isna().sum().sum())
    dtypes = df.dtypes.astype(str).to_dict()
    return (
        f"Rows={df.shape[0]}, Cols={df.shape[1]}, Missing(total)={missing_total}\n"
        f"Dtypes={dtypes}"
    )


def train_baseline_impl(test_size: float = 0.2, random_state: int = 42) -> str:
    """
    Train a baseline model and store it in workspace.
    Classification: LogisticRegression (balanced) vs RandomForestClassifier (optimize weighted F1)
    Regression: Ridge vs RandomForestRegressor (optimize R2)
    """
    if WS.df is None or WS.target is None:
        return "Load data and set target first (load, set target)."

    # Work on a copy (don't mutate the original DF unexpectedly)
    df = WS.df.copy()
    target = WS.target

    # Coerce numeric-looking text columns
    _coerce_numeric_inplace(df)

    problem_type = WS.problem_type or _infer_problem_type(df[target])

    # Split features/target
    X = df.drop(columns=[target])
    y = df[target]

    # Drop ID-like columns from features
    id_cols = _drop_id_like(df)
    if id_cols:
        X = X.drop(columns=[c for c in id_cols if c in X.columns], errors="ignore")

    # Train/test split with safe stratify for classification
    try:
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=test_size, random_state=random_state,
            stratify=y if (problem_type == "classification" and y.nunique() > 1) else None
        )
    except ValueError:
        # Fallback if stratify fails (e.g., tiny classes)
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=test_size, random_state=random_state
        )

    pre = _build_preprocessor(X)

    if problem_type == "classification":
        candidates = {
            "logreg": LogisticRegression(max_iter=2000, class_weight="balanced"),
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
            "precision_weighted": float(precision_score(y_test, pred, average="weighted", zero_division=0)),
            "recall_weighted": float(recall_score(y_test, pred, average="weighted", zero_division=0)),
            "f1_weighted": float(f1_score(y_test, pred, average="weighted", zero_division=0)),
        }

    else:  # regression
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
            "mae": float(mean_absolute_error(y_test, pred)),
        }

    WS.pipeline = best_pipe
    WS.last_metrics = metrics
    WS.problem_type = problem_type
    WS.X_test = X_test
    WS.y_test = y_test

    return (
        f"[ok] Trained. problem_type={problem_type}. "
        f"preprocessing=impute+scale numerics, impute+onehot categoricals; drop id-like={id_cols}. "
        f"metrics={metrics}"
    )


def save_model_impl(path: str) -> str:
    if WS.pipeline is None:
        return "No trained model in workspace. Run: train baseline"
    apath = Path(path).resolve()
    payload = {
        "pipeline": WS.pipeline,
        "target": WS.target,
        "problem_type": WS.problem_type,
        "metrics": WS.last_metrics,
    }
    joblib.dump(payload, apath)
    return f"[ok] Saved model bundle to {apath}"


def eval_impl() -> str:
    """
    Evaluate the last trained model on the stored hold-out (X_test, y_test).
    For classification: accuracy, precision, recall, f1 (weighted), CM, report.
    For regression: R2, RMSE, MAE.
    """
    if WS.pipeline is None or WS.problem_type is None:
        return "[error] No trained model. Run: set target <col> ; train baseline"
    if WS.X_test is None or WS.y_test is None:
        return "[error] No stored test split. Train again to create a hold-out."

    X_test, y_test = WS.X_test, WS.y_test
    model = WS.pipeline

    try:
        y_pred = model.predict(X_test)
    except Exception as e:
        return f"[error] Failed to generate predictions: {e}"

    if WS.problem_type == "classification":
        acc = float(accuracy_score(y_test, y_pred))
        prec = float(precision_score(y_test, y_pred, average="weighted", zero_division=0))
        rec = float(recall_score(y_test, y_pred, average="weighted", zero_division=0))
        f1 = float(f1_score(y_test, y_pred, average="weighted", zero_division=0))
        labels = list(map(str, sorted(pd.unique(y_test))))
        cm = confusion_matrix(y_test, y_pred)
        report = classification_report(y_test, y_pred, zero_division=0)
        return (
            "[ok] evaluation (classification on hold-out)\n"
            f"accuracy={acc:.4f} precision={prec:.4f} recall={rec:.4f} f1_weighted={f1:.4f}\n"
            f"labels={labels}\n"
            f"confusion_matrix=\n{cm}\n\n{report}"
        )
    elif WS.problem_type == "regression":
        r2 = float(r2_score(y_test, y_pred))
        rmse = float(mean_squared_error(y_test, y_pred, squared=False))
        mae = float(mean_absolute_error(y_test, y_pred))
        return (
            "[ok] evaluation (regression on hold-out)\n"
            f"r2={r2:.4f} rmse={rmse:.4f} mae={mae:.4f}"
        )
    return f"[error] Unknown problem_type: {WS.problem_type}"


# =============================================================================
# Tools (wrappers so the agent can call them)
# =============================================================================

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

@tool
def eval_metrics() -> str:
    """Evaluate the last trained model on the stored hold-out."""
    return eval_impl()


TOOLS = [load_csv, set_target, profile_data, train_baseline, save_model, eval_metrics]


SYSTEM_PROMPT = """You are an expert machine-learning assistant.
You collaborate interactively: ask focused questions only when necessary, otherwise propose a concrete plan.
When the user asks you to train/evaluate, prefer calling tools.
Always explain:
- what problem type you inferred (classification/regression),
- what preprocessing you applied,
- what metric you optimized,
- what to do next to improve (feature engineering, CV, tuning, leakage checks).
If you are uncertain, state assumptions explicitly.
"""


# =============================================================================
# Agent factory (compatible with various create_agent signatures)
# =============================================================================

def make_agent(model: ChatOpenAI, checkpointer: InMemorySaver):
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
        mode = "runtime_system_message"

    agent = create_agent(**kwargs)
    print(f"[debug] create_agent configured using: {mode}")
    return agent, mode


# =============================================================================
# Offline command router (avoids LLM for local tasks)
# =============================================================================

def route_command(user_in: str) -> Optional[str]:
    """
    Return a printable string if handled offline; else None to let the LLM handle it.
    """
    s = user_in.strip()
    if not s:
        return ""

    toks = s.split()
    cmd = toks[0].lower()
    low = s.lower()

    # Help
    if cmd in {"help", "commands"}:
        return (
            "Offline commands:\n"
            "  load <path>              - load CSV\n"
            "  profile                  - quick profile\n"
            "  set target <col>         - set target column\n"
            "  train baseline           - train a baseline model\n"
            "  eval                     - evaluate on hold-out\n"
            "  save model <path>        - save joblib bundle\n"
            "Tip: 'train a baseline model' is also accepted."
        )

    # Dataset management
    if cmd == "load" and len(toks) >= 2:
        path = s.split(None, 1)[1]
        return load_csv_impl(path)

    if cmd == "profile" or low == "profile the dataset":
        return profile_data_impl()

    if cmd == "set" and len(toks) >= 3 and toks[1].lower() == "target":
        return set_target_impl(s.split(None, 2)[2])

    # Training variants (catch natural phrasing)
    if ("train" in low) and ("baseline" in low):
        return train_baseline_impl()
    if low in {"train model", "train a model"}:
        return train_baseline_impl()

    # Evaluation
    if cmd in {"eval", "evaluate"} or low in {"eval", "evaluate", "evaluate model", "evaluate the model"}:
        return eval_impl()

    # Save model
    if cmd == "save" and len(toks) >= 3 and toks[1].lower() == "model":
        return save_model_impl(s.split(None, 2)[2])

    return None


# =============================================================================
# Main
# =============================================================================

def main() -> None:
    load_and_validate_env()

    # Build LLM with timeouts/retries; if it fails, continue offline.
    llm = None
    try:
        model_name = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        llm = ChatOpenAI(model=model_name, temperature=0.2, timeout=30, max_retries=3)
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
    print("  eval")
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

        # 1) Try offline/local first (no LLM)
        offline_resp = route_command(user)
        if offline_resp is not None:
            print(f"agent> {offline_resp}\n")
            continue

        # 2) Otherwise, call the LLM agent if available
        if agent is None:
            print("agent> [offline] LLM unavailable; use offline commands (type 'help').\n")
            continue

        # Inject system message at runtime if needed
        if mode == "runtime_system_message":
            messages: List[Dict[str, str]] = [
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