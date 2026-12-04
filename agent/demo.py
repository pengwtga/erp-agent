"""One-shot demo: run a request, auto-approve, print the result."""
import json
import sys

from agent.loop import run, resume


def main():
    request = sys.argv[1] if len(sys.argv) > 1 else "P1 向 S1 补 10 件"
    out = run(request)
    for _ in range(3):
        if out.get("status") != "awaiting_approval":
            break
        print("[approval]", out.get("approval_id"))
        out = resume(out["run_id"], True)
    print(json.dumps(out, ensure_ascii=False, indent=2)[:2000])


if __name__ == "__main__":
    main()
