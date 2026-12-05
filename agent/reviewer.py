"""Second-agent reviewer: checks the final answer against the request and orders."""
import json
import urllib.request

from agent.loop import API, _key


def review(request, answer, orders):
    prompt = (
        "You are a reviewer. Compare the user request, the agent's answer, and the final orders.\n"
        "Return STRICT JSON only: {\"ok\": true|false, \"issues\": \"...\"}.\n"
        "Check: did it perform exactly what was asked, are quantities/prices consistent, "
        "any duplicate or missing orders, any unsafe write.\n\n"
        "REQUEST:\n%s\n\nANSWER:\n%s\n\nORDERS:\n%s" % (
            request, answer, json.dumps(orders, ensure_ascii=False)))
    body = json.dumps({"model": "deepseek-flash", "temperature": 0, "max_tokens": 500,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read().decode())
    content = data["choices"][0]["message"]["content"]
    usage = data.get("usage") or {}
    try:
        start, end = content.index("{"), content.rindex("}") + 1
        out = json.loads(content[start:end])
    except Exception:
        out = {"ok": False, "issues": "unparseable review: " + content[:200]}
    out["usage"] = {"prompt_tokens": usage.get("prompt_tokens", 0),
                    "completion_tokens": usage.get("completion_tokens", 0)}
    return out
