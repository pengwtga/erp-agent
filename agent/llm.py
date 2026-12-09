"""LLM calls, token estimate, context compaction."""
import json
import os
import re
import time
import urllib.error
import urllib.request

from agent.config import API, COMPACT_TOKENS
from agent.store import _trace
from tool_registry import openai_tools

TOOLS = openai_tools()

def _key():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "code-fix-agent", ".env")
    m = re.search(r"DEEPSEEK_API_KEY\s*=\s*(\S+)", open(p).read())
    return m.group(1)

def _estimate_tokens(messages):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 4


def _summarize(transcript):
    body = json.dumps({"model": "deepseek-flash", "temperature": 0, "max_tokens": 600,
                       "messages": [{"role": "user", "content":
                           "Summarize this agent transcript for the agent itself. Keep: facts found "
                           "(part/supplier/price), decisions, pending approvals, tool errors. "
                           "Be concise (<=150 words).\n\n" + transcript}]}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())["choices"][0]["message"]["content"]

def _compact(messages, session_id):
    user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(user_idx) <= 4:
        return messages
    cut = user_idx[-3]
    head, middle, tail = messages[:2], messages[2:cut], messages[cut:]
    try:
        summary = _summarize(json.dumps(middle, ensure_ascii=False)[:12000])
    except Exception:
        return messages
    _trace(session_id, {"kind": "compact", "before": len(messages),
                        "after": 3 + len(tail), "summary_chars": len(summary)})
    return head + [{"role": "user", "content": "[Progress summary] " + summary}] + tail


def _llm(messages):
    body = json.dumps({"model": "deepseek-flash", "messages": messages, "tools": TOOLS,
                       "tool_choice": "auto", "temperature": 0, "max_tokens": 2000}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 400:
                tail = [{"role": m.get("role"), "tc": [c["id"] for c in (m.get("tool_calls") or [])]}
                        for m in messages[-8:]]
                raise RuntimeError("LLM400: %s | tail=%s" % (body[:300], json.dumps(tail, ensure_ascii=False)))
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))
        except Exception:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))
