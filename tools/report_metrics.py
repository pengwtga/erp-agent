#!/usr/bin/env python3
"""Aggregate logs/runs/*.summary.json into a small metrics table."""
import json
import pathlib
import statistics
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
RUNS = ROOT / "logs" / "runs"


def main():
    rows = []
    for p in RUNS.glob("*.summary.json"):
        try:
            rows.append(json.loads(p.read_text()))
        except json.JSONDecodeError:
            continue
    if not rows:
        sys.exit("no summaries in %s" % RUNS)
    def avg(group, f):
        vals = [f(r) for r in group if f(r) is not None]
        return round(sum(vals) / len(vals), 1) if vals else "-"
    def tokens(r):
        u = r.get("usage") or {}
        return u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)
    print("| 状态 | 运行数 | 平均步数 | 平均工具调用 | 平均 tokens | 平均耗时 |")
    print("|---|---|---|---|---|---|")
    for status in sorted({r.get("status", "?") for r in rows}):
        group = [r for r in rows if r.get("status") == status]
        print("| %s | %d | %s | %s | %s | %s |" % (
            status, len(group), avg(group, lambda r: r.get("steps")),
            avg(group, lambda r: r.get("tool_calls")), avg(group, tokens),
            avg(group, lambda r: r.get("elapsed_s"))))
    all_tokens = [tokens(r) for r in rows]
    all_steps = [r.get("steps") for r in rows if r.get("steps")]
    print("\n总计 %d 次运行；tokens 中位数 %d，p95 %d；步数中位数 %s" % (
        len(rows), statistics.median(all_tokens),
        sorted(all_tokens)[max(0, int(len(all_tokens) * 0.95) - 1)],
        statistics.median(all_steps)))


if __name__ == "__main__":
    main()
