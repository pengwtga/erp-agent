"""Runtime constants (env-overridable)."""
import os
import pathlib

ERP = os.environ.get("ERP_URL", "http://127.0.0.1:8901")
API = "https://api.deepseek.com/chat/completions"
STATE_DB = os.environ.get("AGENT_STATE_DB", "/tmp/agent_state.db")
BUDGET = float(os.environ.get("BUDGET", "100000"))
RUNS_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs" / "runs"
STATES = ["NEW", "REQUESTED", "PLANNED", "AWAITING_APPROVAL", "EXECUTING", "RECONCILING", "DONE", "REJECTED", "FAILED"]
COMPACT_TOKENS = int(os.environ.get("COMPACT_TOKENS", "6000"))
RUNS_DIR.mkdir(parents=True, exist_ok=True)
