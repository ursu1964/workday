from __future__ import annotations

"""
agentML3_supabase.py — Offline ML assistant + LangChain agent with Supabase-backed memory
======================================================================================

This is a consolidated, copy/paste-ready version of agentML3 upgraded to use Supabase as
persistent memory (messages/sessions/user_facts). It keeps the same spirit of the original:
- Offline commands for CSV -> profile -> set target -> train baseline -> eval -> save model
- LLM agent for natural-language guidance and tool-calling
- Memory: saves each turn to Supabase and retrieves relevant past messages via RPC
          `search_user_messages` before answering

Supabase prerequisites (run in your Supabase project "Memory")
-------------------------------------------------------------
1) Tables in public schema:
   - sessions(id uuid, user_id uuid, started_at timestamptz, ended_at timestamptz, metadata jsonb)
   - messages(id uuid, user_id uuid, session_id uuid, role text, content text, created_at timestamptz, metadata jsonb)
   - user_facts(id uuid, user_id uuid, fact_type text, fact_value text, confidence numeric, ...)

2) RLS enabled + policies: users can only access their own rows

3) Search function (RPC):
   - name: search_user_messages
   - params: search_query text, user_uuid uuid, max_results int default 10
   - behavior: full-text search on messages.content, filter by user_uuid, order by rank

Environment (.env)
------------------
OpenAI (optional if you only use offline commands):
- OPENAI_API_KEY=...
- OPENAI_MODEL=gpt-4o-mini   (optional)

Supabase (recommended: RLS login mode):
- SUPABASE_URL=https://<project>.supabase.co
- SUPABASE_ANON_KEY=...
- SUPABASE_EMAIL=...
- SUPABASE_PASSWORD=...

Optional debugging:
- AGENT_DEBUG=1

Security note
-------------
Do NOT use SUPABASE_SERVICE_ROLE_KEY on untrusted clients. This script supports service role
mode for trusted backend usage only (advanced).

Usage
-----
python agentML3_supabase.py

In the prompt:
  load data1.csv
  profile
  set target <column>
  train baseline
  eval
  save model model.joblib

Memory:
  memory status
  memory on
  memory off
  memory test
"""

import os
import sys
import traceback
import inspect
from dataclasses import dataclass
from typing import Optional, Dict, Any, List
from pathlib import Path as _Path

from dotenv import load_dotenv

import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.impute import SimpleImputer
from sklearn.metrics import (
    accuracy_score, precision_score, recall_score, f1_score,
    r2_score, mean_squared_error, mean_absolute_error,
    classification_report,
)
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
import joblib

from langchain.tools import tool
from langchain.agents import create_agent
from langgraph.checkpoint.memory import InMemorySaver
from langchain_openai import ChatOpenAI

DEBUG = os.getenv("AGENT_DEBUG", "0").strip().lower() in {"1", "true", "yes", "y"}


# =============================================================================
# Supabase memory (optional)
# =============================================================================

@dataclass
class SupabaseSession:
    user_id: str
    access_token: str


class SupabaseMemory:
    """
    Minimal Supabase-backed memory:
    - login (email/password) OR service role
    - start a DB sessions row per run
    - save messages to messages table
    - search messages using RPC search_user_messages
    """
    def __init__(self) -> None:
        self.enabled = False
        self.mode: str = "disabled"
        self.client = None
        self.session: Optional[SupabaseSession] = None
        self.session_id: Optional[str] = None

        self.url = os.getenv("SUPABASE_URL", "").strip()
        self.anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
        self.service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()

        if not self.url:
            return

        try:
            from supabase import create_client  # type: ignore
        except Exception as e:
            if DEBUG:
                print("[debug] Supabase import failed:", repr(e))
            return

        if self.service_key:
            self.client = create_client(self.url, self.service_key)
            self.mode = "service_role"
            self.enabled = True
            if DEBUG:
                print("[debug] SupabaseMemory enabled (service_role)")
        elif self.anon_key:
            self.client = create_client(self.url, self.anon_key)
            self.mode = "anon"
            self.enabled = True
            if DEBUG:
                print("[debug] SupabaseMemory enabled (anon+login)")
        else:
            return

    def login_password(self) -> Optional[SupabaseSession]:
        """
        Authenticate as a normal user (RLS applies).
        Requires SUPABASE_EMAIL + SUPABASE_PASSWORD.
        """
        if not self.enabled or self.client is None:
            return None
        if self.mode == "service_role":
            return None

        email = os.getenv("SUPABASE_EMAIL", "").strip()
        password = os.getenv("SUPABASE_PASSWORD", "").strip()
        if not email or not password:
            return None

        res = self.client.auth.sign_in_with_password({"email": email, "password": password})
        if not res.session or not res.user:
            return None
        self.session = SupabaseSession(user_id=res.user.id, access_token=res.session.access_token)
        return self.session

    def _ensure_user_id(self) -> Optional[str]:
        """
        Return a user_id to satisfy FK constraints.
        - RLS mode: logs in and uses res.user.id
        - service_role mode: requires SUPABASE_USER_ID (valid auth.users UUID)
        """
        if not self.enabled:
            return None

        if self.mode == "service_role":
            uid = os.getenv("SUPABASE_USER_ID", "").strip()
            return uid or None

        if not self.session:
            self.login_password()
        return self.session.user_id if self.session else None

    def start_run_session(self, metadata: Optional[Dict[str, Any]] = None) -> None:
        if not self.enabled or self.client is None:
            return
        user_id = self._ensure_user_id()
        if not user_id:
            if DEBUG:
                print("[debug] start_run_session: no user_id (login missing?)")
            return
        try:
            row = (
                self.client.table("sessions")
                .insert({"user_id": user_id, "metadata": metadata or {}})
                .execute()
                .data[0]
            )
            self.session_id = row["id"]
        except Exception as e:
            if DEBUG:
                print("[debug] start_run_session failed:", repr(e))
            self.session_id = None

    def save_message(self, role: str, content: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        if not self.enabled or self.client is None:
            return
        if role not in ("user", "assistant", "system", "tool"):
            return
        user_id = self._ensure_user_id()
        if not user_id:
            return
        try:
            payload = {
                "user_id": user_id,
                "session_id": self.session_id,
                "role": role,
                "content": content,
                "metadata": metadata or {},
            }
            self.client.table("messages").insert(payload).execute()
        except Exception as e:
            if DEBUG:
                print("[debug] save_message failed:", repr(e))

    def search_messages(self, query: str, max_results: int = 5) -> List[Dict[str, Any]]:
        if not self.enabled or self.client is None:
            return []
        user_id = self._ensure_user_id()
        if not user_id:
            return []
        try:
            res = self.client.rpc(
                "search_user_messages",
                {"search_query": query, "user_uuid": user_id, "max_results": max_results},
            ).execute()
            return res.data or []
        except Exception as e:
            if DEBUG:
                print("[debug] search_messages failed:", repr(e))
            return []


# =============================================================================
# Env + utilities
# =============================================================================

def get_script_dir() -> _Path:
    try:
        return _Path(__file__).resolve().parent
    except NameError:
        return _Path.cwd()


def load_env() -> None:
    script_dir = get_script_dir()
    load_dotenv(dotenv_path=_Path.cwd() / ".env", override=False)
    load_dotenv(dotenv_path=script_dir / ".env", override=False)


# =============================================================================
# Offline ML state + helpers
# =============================================================================

@dataclass
class MLState:
    df: Optional[pd.DataFrame] = None
    target: Optional[str] = None
    X_train: Optional[pd.DataFrame] = None
    X_test: Optional[pd.DataFrame] = None
    y_train: Optional[pd.Series] = None
    y_test: Optional[pd.Series] = None
    pipeline: Optional[Pipeline] = None
    problem_type: Optional[str] = None


STATE = MLState()


def infer_problem_type(y: pd.Series) -> str:
    nunique = y.nunique(dropna=True)
    if y.dtype == "object" or nunique <= 20:
        return "classification"
    return "regression"


def load_csv_impl(path: str) -> str:
    p = _Path(path).expanduser()
    if not p.exists():
        p2 = get_script_dir() / path
        if p2.exists():
            p = p2
        else:
            return f"❌ File not found: {path}"

    try:
        df = pd.read_csv(p)
    except Exception as e:
        return f"❌ Failed to read CSV: {e!r}"

    STATE.df = df
    STATE.target = None
    STATE.pipeline = None
    STATE.problem_type = None
    return f"✅ Loaded CSV: shape={df.shape}. Columns: {list(df.columns)}"


def profile_data_impl() -> str:
    if STATE.df is None:
        return "❌ No dataset loaded. Use: load <path>"
    df = STATE.df
    missing = df.isna().sum().sort_values(ascending=False).head(10)
    return (
        f"Dataset shape: {df.shape}\n"
        f"Columns: {list(df.columns)}\n"
        f"Missing values (top 10):\n{missing}\n\n"
        f"Sample (first 5 rows):\n{df.head(5).to_string(index=False)}"
    )


def set_target_impl(col: str) -> str:
    if STATE.df is None:
        return "❌ No dataset loaded. Use: load <path>"
    if col not in STATE.df.columns:
        return f"❌ Target column not found: {col}"
    STATE.target = col
    return f"✅ Target set to: {col}"


def train_baseline_impl() -> str:
    if STATE.df is None:
        return "❌ No dataset loaded. Use: load <path>"
    if not STATE.target:
        return "❌ Target not set. Use: set target <col>"

    df = STATE.df.copy()
    y = df[STATE.target]
    X = df.drop(columns=[STATE.target])

    problem_type = infer_problem_type(y)
    STATE.problem_type = problem_type

    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=42,
        stratify=y if problem_type == "classification" else None
    )

    STATE.X_train, STATE.X_test, STATE.y_train, STATE.y_test = X_train, X_test, y_train, y_test

    num_cols = X.select_dtypes(include=["number"]).columns.tolist()
    cat_cols = [c for c in X.columns if c not in num_cols]

    numeric_transformer = Pipeline(steps=[
        ("imputer", SimpleImputer(strategy="median")),
        ("scaler", StandardScaler()),
    ])

    categorical_transformer = Pipeline(steps=[
        ("imputer", SimpleImputer(strategy="most_frequent")),
        ("onehot", OneHotEncoder(handle_unknown="ignore")),
    ])

    preprocessor = ColumnTransformer(
        transformers=[
            ("num", numeric_transformer, num_cols),
            ("cat", categorical_transformer, cat_cols),
        ]
    )

    if problem_type == "classification":
        model = RandomForestClassifier(n_estimators=200, random_state=42)
    else:
        model = RandomForestRegressor(n_estimators=200, random_state=42)

    pipeline = Pipeline(steps=[("preprocess", preprocessor), ("model", model)])
    pipeline.fit(X_train, y_train)
    STATE.pipeline = pipeline

    return (
        f"✅ Trained baseline {problem_type} model.\n"
        f"- Features: {X.shape[1]} (numeric={len(num_cols)}, categorical={len(cat_cols)})\n"
        "Next: run 'eval' to see metrics."
    )


def eval_impl() -> str:
    if STATE.pipeline is None or STATE.X_test is None or STATE.y_test is None:
        return "❌ No trained model. Run: train baseline"

    pipe = STATE.pipeline
    X_test = STATE.X_test
    y_test = STATE.y_test
    problem_type = STATE.problem_type or "unknown"
    y_pred = pipe.predict(X_test)

    if problem_type == "classification":
        acc = accuracy_score(y_test, y_pred)
        prec = precision_score(y_test, y_pred, average="weighted", zero_division=0)
        rec = recall_score(y_test, y_pred, average="weighted", zero_division=0)
        f1 = f1_score(y_test, y_pred, average="weighted", zero_division=0)
        return (
            "Classification metrics:\n"
            f"- accuracy:  {acc:.4f}\n"
            f"- precision: {prec:.4f}\n"
            f"- recall:    {rec:.4f}\n"
            f"- f1:        {f1:.4f}\n\n"
            f"{classification_report(y_test, y_pred, zero_division=0)}"
        )

    r2 = r2_score(y_test, y_pred)
    rmse = mean_squared_error(y_test, y_pred, squared=False)
    mae = mean_absolute_error(y_test, y_pred)
    return (
        "Regression metrics:\n"
        f"- r2:   {r2:.4f}\n"
        f"- rmse: {rmse:.4f}\n"
        f"- mae:  {mae:.4f}"
    )


def save_model_impl(path: str) -> str:
    if STATE.pipeline is None:
        return "❌ No trained model. Run: train baseline"
    p = _Path(path).expanduser()
    try:
        joblib.dump(
            {"pipeline": STATE.pipeline, "target": STATE.target, "problem_type": STATE.problem_type},
            p
        )
        return f"✅ Saved model bundle to: {p}"
    except Exception as e:
        return f"❌ Failed to save model: {e!r}"


# =============================================================================
# Tool wrappers (LLM tool calling)
# =============================================================================

@tool
def load_csv(path: str) -> str:
    """Load a CSV dataset from a local file path."""
    return load_csv_impl(path)

@tool
def profile_data() -> str:
    """Show dataset profile and basic stats."""
    return profile_data_impl()

@tool
def set_target(column: str) -> str:
    """Set the target column for modeling."""
    return set_target_impl(column)

@tool
def train_baseline() -> str:
    """Train a baseline model (RF classifier/regressor) with preprocessing."""
    return train_baseline_impl()

@tool
def eval_metrics() -> str:
    """Evaluate the last trained model on the hold-out split."""
    return eval_impl()

@tool
def save_model(path: str) -> str:
    """Save the trained pipeline to a joblib bundle."""
    return save_model_impl(path)

TOOLS = [load_csv, profile_data, set_target, train_baseline, eval_metrics, save_model]


SYSTEM_PROMPT = """You are an expert machine-learning assistant.
You collaborate interactively. Prefer calling tools for concrete actions (load/profile/train/eval/save).
Always explain:
- what problem type you inferred (classification/regression),
- what preprocessing you applied,
- what metric you reported,
- practical next steps (tuning, CV, leakage checks).
Be concise and correct.
"""


def make_agent(model: ChatOpenAI, checkpointer: InMemorySaver):
    """
    create_agent signature differs across versions; detect parameters safely.
    """
    sig = inspect.signature(create_agent)
    params = sig.parameters

    kwargs: Dict[str, Any] = {"model": model, "tools": TOOLS}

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
    if DEBUG:
        print(f"[debug] create_agent mode: {mode}")
    return agent, mode


# =============================================================================
# Command router (offline first)
# =============================================================================

def route_command(user_in: str) -> Optional[str]:
    s = user_in.strip()
    if not s:
        return ""

    low = s.lower()
    toks = s.split()
    cmd = toks[0].lower()

    if cmd in {"help", "commands"}:
        return (
            "Offline commands:\n"
            "  load <path>              - load CSV\n"
            "  profile                  - quick profile\n"
            "  set target <col>         - set target column\n"
            "  train baseline           - train a baseline model\n"
            "  eval                     - evaluate on hold-out\n"
            "  save model <path>        - save joblib bundle\n\n"
            "Memory commands:\n"
            "  memory status            - show memory status\n"
            "  memory on/off            - enable/disable Supabase memory (if configured)\n"
            "  memory test              - quick DB/RPC check\n"
        )

    if low in {"memory", "memory status"}:
        return "__MEMORY_STATUS__"
    if low == "memory on":
        return "__MEMORY_ON__"
    if low == "memory off":
        return "__MEMORY_OFF__"
    if low == "memory test":
        return "__MEMORY_TEST__"

    if cmd == "load" and len(toks) >= 2:
        return load_csv_impl(s.split(None, 1)[1])

    if cmd == "profile":
        return profile_data_impl()

    if cmd == "set" and len(toks) >= 3 and toks[1].lower() == "target":
        return set_target_impl(s.split(None, 2)[2])

    if "train" in low and "baseline" in low:
        return train_baseline_impl()

    if cmd in {"eval", "evaluate"}:
        return eval_impl()

    if cmd == "save" and len(toks) >= 3 and toks[1].lower() == "model":
        return save_model_impl(s.split(None, 2)[2])

    return None


def build_memory_context(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return ""
    lines = []
    for r in rows:
        role = r.get("role", "user")
        content = (r.get("content") or "").strip().replace("\n", " ")
        if len(content) > 280:
            content = content[:280] + "…"
        lines.append(f"- ({role}) {content}")
    return (
        "Relevant prior messages from this user (memory):\n"
        + "\n".join(lines)
        + "\n"
    )


# =============================================================================
# Main
# =============================================================================

def main() -> None:
    load_env()

    # Setup Supabase memory (optional)
    db = SupabaseMemory()
    memory_enabled = bool(db.enabled)
    if db.enabled:
        db.start_run_session(metadata={"agent": "agentML3_supabase"})
    else:
        if DEBUG:
            print("[debug] SupabaseMemory disabled (missing env vars or supabase package)")

    # Setup LLM (optional)
    llm = None
    try:
        model_name = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        llm = ChatOpenAI(model=model_name, temperature=0.2, timeout=30, max_retries=3)
    except Exception as e:
        print("ℹ️  LLM unavailable. Offline commands still work. Details:", repr(e))

    agent = None
    mode = "offline"
    if llm is not None:
        try:
            agent, mode = make_agent(llm, InMemorySaver())
        except Exception as e:
            print("⚠️  Failed to create agent. Offline mode only. Details:", repr(e))
            agent = None
            mode = "offline"

    thread_id = "ml-chat-1"

    print("\nML Expert Agent (Supabase Memory) — type 'exit' to quit.\n")
    print("Type 'help' to see commands.\n")
    if db.enabled:
        print("✅ Supabase memory configured. (Use 'memory status')\n")
    else:
        print("⚠️  Supabase memory not configured. (Set SUPABASE_URL + ANON_KEY + EMAIL/PASSWORD)\n")

    while True:
        try:
            user = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break

        if not user:
            continue
        if user.lower() in {"exit", "quit"}:
            break

        # Save user message
        if memory_enabled and db.enabled:
            db.save_message("user", user, metadata={"thread_id": thread_id})

        # Offline routing
        offline = route_command(user)
        if offline is not None:
            if offline == "__MEMORY_STATUS__":
                print(
                    "agent> Memory status:\n"
                    f"- configured: {db.enabled}\n"
                    f"- enabled_now: {memory_enabled}\n"
                    f"- mode: {db.mode}\n"
                    "Tip: For RLS mode set SUPABASE_ANON_KEY + SUPABASE_EMAIL + SUPABASE_PASSWORD.\n"
                )
                continue

            if offline == "__MEMORY_ON__":
                memory_enabled = bool(db.enabled)
                print(f"agent> Memory enabled: {memory_enabled}\n")
                continue

            if offline == "__MEMORY_OFF__":
                memory_enabled = False
                print("agent> Memory disabled for this run.\n")
                continue

            if offline == "__MEMORY_TEST__":
                if not db.enabled:
                    print("agent> Memory test: Supabase not configured.\n")
                    continue
                if not memory_enabled:
                    print("agent> Memory test: memory is OFF. Run 'memory on' then 'memory test'.\n")
                    continue
                try:
                    db.save_message("user", "__memory_test_ping__")
                    rows = db.search_messages("memory_test_ping", max_results=3)
                    print(
                        "agent> Memory test results:\n"
                        f"- mode: {db.mode}\n"
                        f"- session_id: {db.session_id}\n"
                        f"- rpc_rows: {len(rows)}\n"
                        "Tip: If rpc_rows=0, ensure your RPC function exists and uses full-text search.\n"
                    )
                except Exception as e:
                    print("agent> Memory test failed:", repr(e), "\n")
                continue

            # Normal offline response
            print(f"agent> {offline}\n")
            if memory_enabled and db.enabled:
                db.save_message("assistant", offline, metadata={"thread_id": thread_id, "offline": True})
            continue

        # LLM path
        if agent is None:
            msg = "[offline] LLM unavailable; use offline commands (type 'help')."
            print(f"agent> {msg}\n")
            if memory_enabled and db.enabled:
                db.save_message("assistant", msg, metadata={"thread_id": thread_id, "offline": True})
            continue

        memory_context = ""
        if memory_enabled and db.enabled:
            rows = db.search_messages(user, max_results=5)
            memory_context = build_memory_context(rows)

        augmented_user = f"{memory_context}\nUser question: {user}" if memory_context else user

        if mode == "runtime_system_message":
            messages: List[Dict[str, str]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": augmented_user},
            ]
        else:
            messages = [{"role": "user", "content": augmented_user}]

        try:
            result = agent.invoke({"messages": messages}, {"configurable": {"thread_id": thread_id}})
            last_msg = result["messages"][-1]
            content = getattr(last_msg, "content", str(last_msg))
            print(f"agent> {content}\n")

            if memory_enabled and db.enabled:
                db.save_message("assistant", content, metadata={"thread_id": thread_id})
        except Exception as e:
            print("❌ Agent call failed:", repr(e))
            if DEBUG:
                traceback.print_exc()
            msg = f"[error] {type(e).__name__}: {e}"
            print(f"agent> {msg}\n")
            if memory_enabled and db.enabled:
                db.save_message("assistant", msg, metadata={"thread_id": thread_id, "error": True})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[fatal] {e}", file=sys.stderr)
        if DEBUG:
            traceback.print_exc()
        raise
