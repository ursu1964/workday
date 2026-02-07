from __future__ import annotations

import os
import sys
import inspect
from dataclasses import dataclass
from typing import Optional, Dict, Any, List

from dotenv import load_dotenv

import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, f1_score, r2_score, mean_squared_error
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
import joblib

from langchain.tools import tool
from langchain.agents import create_agent
from langgraph.checkpoint.memory import InMemorySaver
from langchain_openai import ChatOpenAI


# ----------------------------
# Env + Diagnostics
# ----------------------------
def load_and_validate_env() -> None:
    load_dotenv(override=False)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(dotenv_path=os.path.join(script_dir, ".env"), override=False)

    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "OPENAI_API_KEY not found.\n"
            "Fix: add OPENAI_API_KEY=... to .env (same folder as script) or export it."
        )

    if key.endswith(">"):
        raise RuntimeError(
            "OPENAI_API_KEY ends with '>' (likely copied with a prompt character). "
            "Remove the trailing '>' from .env."
        )
    if key.startswith(("'", '"')) or key.endswith(("'", '"')):
        raise RuntimeError(
            "OPENAI_API_KEY appears to include quotes. "
            "Use OPENAI_API_KEY=sk-... with no surrounding quotes."
        )

    masked = key[:4] + "..." + key[-4:] if len(key) >= 8 else "***"
    print(f"[debug] OPENAI_API_KEY detected: {masked}")


# ----------------------------
# Workspace (session state)
# ----------------------------
@dataclass
class Workspace:
    df: Optional[pd.DataFrame] = None
    target: Optional[str] = None
    problem_type: Optional[str] = None  # "classification" | "regression"
    pipeline: Optional[Pipeline] = None
    last_metrics: Dict[str, Any] = None


WS = Workspace(last_metrics={})


# ----------------------------
# Helpers
# ----------------------------
def _infer_problem_type(y: pd.Series) -> str:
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


# ----------------------------
# Tools
# ----------------------------
@tool
def load_csv(path: str) -> str:
    """Load a CSV file into the agent workspace. Returns shape and columns."""
    df = pd.read_csv(path)
    WS.df = df
    WS.target = None
    WS.problem_type = None
    WS.pipeline = None
    WS.last_metrics = {}
    return f"Loaded {path}. Shape={df.shape}. Columns={list(df.columns)}"


@tool
def set_target(column: str) -> str:
    """Set the target column for supervised learning."""
    if WS.df is None:
        return "No dataset loaded. Use load_csv(path) first."
    if column not in WS.df.columns:
        return f"Column '{column}' not found. Available: {list(WS.df.columns)}"
    WS.target = column
    WS.problem_type = _infer_problem_type(WS.df[column])
    return f"Target set to '{column}'. Inferred problem_type={WS.problem_type}."


@tool
def profile_data() -> str:
    """Return basic dataset profile (rows, cols, missing values, dtypes)."""
    if WS.df is None:
        return "No dataset loaded. Use load_csv(path) first."
    df = WS.df
    missing_total = int(df.isna().sum().sum())
    dtypes = df.dtypes.astype(str).to_dict()
    return (
        f"Rows={df.shape[0]}, Cols={df.shape[1]}, Missing(total)={missing_total}\n"
        f"Dtypes={dtypes}"
    )


@tool
def train_baseline(test_size: float = 0.2, random_state: int = 42) -> str:
    """
    Train a baseline model and store it in workspace.
    Classification: LogisticRegression vs RandomForestClassifier (optimize weighted F1)
    Regression: Ridge vs RandomForestRegressor (optimize R2)
    """
    if WS.df is None or WS.target is None:
        return "Load data and set target first (load_csv, set_target)."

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
        stratify=y if problem_type == "classification" else None,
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
            score = f1_score(y_test, pred, average="weighted")
            if score > best_score:
                best_score = score
                best_name, best_pipe = name, pipe

        pred = best_pipe.predict(X_test)
        metrics = {
            "chosen_model": best_name,
            "accuracy": float(accuracy_score(y_test, pred)),
            "f1_weighted": float(f1_score(y_test, pred, average="weighted")),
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
        f"Trained. problem_type={problem_type}. "
        f"preprocessing=impute+scale numerics, impute+onehot categoricals. "
        f"metrics={metrics}"
    )


@tool
def save_model(path: str) -> str:
    """Save the trained pipeline + metadata as a joblib bundle."""
    if WS.pipeline is None:
        return "No trained model in workspace. Run train_baseline() first."
    bundle = {
        "pipeline": WS.pipeline,
        "target": WS.target,
        "problem_type": WS.problem_type,
        "metrics": WS.last_metrics,
    }
    joblib.dump(bundle, path)
    return f"Saved model bundle to {path}"


TOOLS = [load_csv, set_target, profile_data, train_baseline, save_model]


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


# ----------------------------
# Agent factory: compatible with different create_agent signatures
# ----------------------------
def make_agent(model: ChatOpenAI, checkpointer: InMemorySaver):
    sig = inspect.signature(create_agent)
    params = sig.parameters

    kwargs = {"model": model, "tools": TOOLS}

    # checkpointer exists in most langgraph-powered agent versions
    if "checkpointer" in params:
        kwargs["checkpointer"] = checkpointer

    # Different versions name the system prompt differently (or not at all)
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
        # fallback: we’ll inject system message at runtime
        mode = "runtime_system_message"

    agent = create_agent(**kwargs)
    print(f"[debug] create_agent configured using: {mode}")
    return agent, mode


def main() -> None:
    load_and_validate_env()

    model = ChatOpenAI(model="gpt-4.1-mini", temperature=0.2)
    checkpointer = InMemorySaver()

    agent, mode = make_agent(model, checkpointer)

    thread_id = "ml-chat-1"

    print("\nML Expert Agent — type 'exit' to quit.\n")
    print("Examples:")
    print("  load ./data.csv")
    print("  profile the dataset")
    print("  set target churn")
    print("  train a baseline model")
    print("  save the model to ./model.joblib\n")

    while True:
        user = input("you> ").strip()
        if not user:
            continue
        if user.lower() in {"exit", "quit"}:
            break

        # If we couldn't pass a system prompt in create_agent(), inject it each turn
        messages: List[Dict[str, str]]
        if mode == "runtime_system_message":
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ]
        else:
            messages = [{"role": "user", "content": user}]

        result = agent.invoke(
            {"messages": messages},
            {"configurable": {"thread_id": thread_id}},
        )

        last_msg = result["messages"][-1]
        content = getattr(last_msg, "content", str(last_msg))
        print(f"agent> {content}\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[fatal] {e}", file=sys.stderr)
        sys.exit(1)

