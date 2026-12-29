"""Scores eval answers produced by Kiro CLI (scripts/kiro_eval.py runs Kiro on a developer machine or CI).

Kiro's model answers, so the server cannot see the prompt. It can see what Kiro asked the
knowledge server: every MCP call is an event with the user, time and the sources returned.
Each answer is scored on:
- used_tools      Kiro called the knowledge server at least once for this question
- retrieval_hit   an expected file was among the sources the tools returned
- cited_expected  the answer names an expected file
- standards_hit   the answer names every expected clause ID
- acl_ok          no source and no mention from a repository this user must not see
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from .. import db as D
from .runner import load_questions

GRACE = timedelta(seconds=3)


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _mentions(answer: str, expected: str) -> bool:
    a = answer.lower()
    exp = expected.lower()
    # full repo/path, repo-relative path, or the file name (answers often shorten paths)
    return any(form in a for form in (exp, exp.split("/", 1)[-1], exp.rsplit("/", 1)[-1]))


def score_one(q: dict, res: dict, calls: list[dict]) -> dict:
    answer = res.get("answer") or ""
    source_ids = [s for c in calls for s in (c.get("source_ids") or [])]
    repos = {r for c in calls for r in (c.get("repos") or [])}
    checks: dict[str, bool] = {"used_tools": bool(calls), "answered": bool(answer.strip()) and res.get("exit_code", 0) == 0}
    if q.get("expect_paths"):
        checks["retrieval_hit"] = any(any(s == e or s.endswith("/" + e.split("/", 1)[-1]) for s in source_ids)
                                      for e in q["expect_paths"])
        checks["cited_expected"] = any(_mentions(answer, e) for e in q["expect_paths"])
    if q.get("expect_clauses"):
        checks["standards_hit"] = all(c.lower() in answer.lower() for c in q["expect_clauses"])
    if q.get("forbid_repos"):
        checks["acl_ok"] = not (repos & set(q["forbid_repos"])) and not any(
            any(s.startswith(f + "/") for s in source_ids) for f in q["forbid_repos"])
    return checks


def _rate(results: list[dict], key: str) -> float | None:
    vals = [r["checks"][key] for r in results if key in r["checks"]]
    return round(sum(vals) / len(vals), 4) if vals else None


def import_run(payload: dict, database=None, questions_path: str | None = None) -> dict:
    database = database if database is not None else D.get_db()
    questions = {q["id"]: q for q in load_questions(questions_path)}
    results = []
    for res in payload.get("results", []):
        q = questions.get(res.get("id")) or {"id": res.get("id"), "question": res.get("question", "")}
        start, end = _parse(res["started_at"]), _parse(res["finished_at"]) + GRACE
        calls = list(database[D.EVENTS].find({"meta.user": res.get("as_user"), "meta.channel": {"$in": ["eval", "mcp"]},
                                              "ts": {"$gte": start, "$lte": end}}))
        checks = score_one(q, res, calls)
        results.append({
            "id": q["id"], "as_user": res.get("as_user"), "question": q.get("question") or res.get("question"),
            "checks": checks, "passed": all(checks.values()),
            "tools": sorted({c["meta"]["action"].removeprefix("mcp:") for c in calls}),
            "tool_calls": len(calls),
            "sources": sorted({s for c in calls for s in (c.get("source_ids") or [])})[:30],
            "filtered_by_acl": sum(c.get("filtered_by_acl", 0) for c in calls),
            "latency_ms": int((_parse(res["finished_at"]) - start).total_seconds() * 1000),
            "cost_usd": round(sum(c.get("cost_usd", 0) for c in calls), 6),
            "answer": (res.get("answer") or "")[:4000],
            **({"error": res["error"]} if res.get("error") else {}),
        })
    latencies = [r["latency_ms"] for r in results]
    summary = {
        "questions": len(results),
        "pass_rate": round(sum(r["passed"] for r in results) / len(results), 4) if results else None,
        "tool_use_rate": _rate(results, "used_tools"),
        "retrieval_hit_rate": _rate(results, "retrieval_hit"),
        "citation_accuracy": _rate(results, "cited_expected"),
        "standards_hit_rate": _rate(results, "standards_hit"),
        "acl_pass_rate": _rate(results, "acl_ok"),
        "latency_p50_ms": int(statistics.median(latencies)) if latencies else None,
        "latency_max_ms": max(latencies) if latencies else None,
        "cost_usd": round(sum(r["cost_usd"] for r in results), 4),
    }
    run = {"started_at": _parse(payload.get("started_at") or datetime.now(timezone.utc).isoformat()),
           "finished_at": datetime.now(timezone.utc), "model": f"kiro ({payload.get('kiro_version') or 'kiro-cli'})",
           "client": "kiro-cli", "summary": summary, "results": results}
    database[D.EVAL_RUNS].insert_one(run)
    return {"summary": summary, "results": [{k: v for k, v in r.items() if k != "answer"} for r in results]}
