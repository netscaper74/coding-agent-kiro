#!/usr/bin/env python3
"""Runs the eval questions through real Kiro (headless Kiro CLI) and sends the answers for scoring.

Standard library only. Needs:
  - kiro-cli on PATH and KIRO_API_KEY set (an admin enables API keys in the Kiro console)
  - the knowledge server URL and an admin token (to upload results)
  - a token per eval user (read from config/users.yaml, or --token alice=... )

  KIRO_API_KEY=ksk_... python3 scripts/kiro_eval.py --server https://repo-agent.example.com \
      --admin-token admin-demo-4x8p6

Each question runs in a fresh temporary workspace that contains only the .kiro/ template
pointed at the knowledge server with that user's token, so Kiro can reach the code only
through the MCP tools. The server scores each answer against the MCP calls Kiro made.

The Kiro command can be changed with KIRO_EVAL_CMD (the question is appended as the last
argument). Default: kiro-cli chat --no-interactive --trust-all-tools
Check the flags against your Kiro CLI version (`kiro-cli chat --help`).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "kiro" / "template" / ".kiro"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
DEFAULT_CMD = "kiro-cli chat --no-interactive --trust-all-tools"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_questions(path: Path) -> list[dict]:
    """Tiny reader for eval/questions.yaml (id, as_user, question, repos)."""
    qs, cur = [], None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        m = re.match(r"^\s*-\s+id:\s*(.+)$", line)
        if m:
            cur = {"id": m.group(1).strip()}
            qs.append(cur)
            continue
        m = re.match(r"^\s+(as_user|question):\s*(.+)$", line)
        if cur is not None and m:
            cur[m.group(1)] = m.group(2).strip().strip('"')
        m = re.match(r"^\s+repos:\s*\[(.*)\]$", line)
        if cur is not None and m:
            cur["repos"] = [r.strip() for r in m.group(1).split(",") if r.strip()]
    return [q for q in qs if q.get("question") and q.get("as_user")]


def load_tokens(path: Path) -> dict[str, str]:
    """Tiny reader for config/users.yaml: maps user -> token."""
    tokens, token = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*-?\s*token:\s*(\S+)", line)
        if m:
            token = m.group(1)
        m = re.match(r"^\s*user:\s*(\S+)", line)
        if m and token:
            tokens[m.group(1)] = token
            token = None
    return tokens


def workspace(server: str, token: str, repos: list[str] | None) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="kiro-eval-"))
    shutil.copytree(TEMPLATE, tmp / ".kiro")
    mcp = {"mcpServers": {"repo-knowledge": {
        "url": server.rstrip("/") + "/mcp",
        "headers": {"Authorization": f"Bearer {token}", "X-Client-IDE": "kiro-eval",
                    **({"X-Repo-Agent-Repos": ",".join(repos)} if repos else {})}}}}
    (tmp / ".kiro/settings/mcp.json").write_text(json.dumps(mcp, indent=2))
    (tmp / ".kiro/hooks").exists() and shutil.rmtree(tmp / ".kiro/hooks")  # no file edits in evals
    return tmp


def run_question(q: dict, server: str, token: str, cmd: list[str], timeout: int) -> dict:
    ws = workspace(server, token, q.get("repos"))
    started = now()
    try:
        proc = subprocess.run(cmd + [q["question"]], cwd=ws, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "NO_COLOR": "1"})
        answer, code, err = ANSI.sub("", proc.stdout).strip(), proc.returncode, ANSI.sub("", proc.stderr).strip()
    except subprocess.TimeoutExpired:
        answer, code, err = "", 124, f"timed out after {timeout}s"
    except OSError as exc:
        answer, code, err = "", 127, str(exc)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    res = {"id": q["id"], "as_user": q["as_user"], "question": q["question"], "answer": answer[-12000:],
           "exit_code": code, "started_at": started, "finished_at": now()}
    if code != 0:
        res["error"] = err[-500:] or f"exit code {code}"
    return res


def kiro_version(cmd0: str) -> str:
    try:
        return subprocess.run([cmd0, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception:
        return ""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", required=True, help="knowledge server base URL")
    p.add_argument("--admin-token", required=True)
    p.add_argument("--questions", default=str(ROOT / "eval/questions.yaml"))
    p.add_argument("--users", default=str(ROOT / "config/users.yaml"))
    p.add_argument("--token", action="append", default=[], help="user=token (overrides users.yaml)")
    p.add_argument("--only", action="append", help="question id to run (repeatable)")
    p.add_argument("--timeout", type=int, default=300)
    args = p.parse_args()

    if not os.environ.get("KIRO_API_KEY"):
        print("! KIRO_API_KEY is not set; headless Kiro CLI may ask for an interactive login.")
    cmd = shlex.split(os.environ.get("KIRO_EVAL_CMD", DEFAULT_CMD))
    if not shutil.which(cmd[0]):
        print(f"✘ {cmd[0]} not found on PATH")
        return 1
    tokens = load_tokens(Path(args.users)) if Path(args.users).exists() else {}
    tokens.update(dict(t.split("=", 1) for t in args.token))
    questions = [q for q in load_questions(Path(args.questions)) if not args.only or q["id"] in args.only]

    started = now()
    results = []
    for q in questions:
        token = tokens.get(q["as_user"])
        if not token:
            print(f"  skip {q['id']}: no token for {q['as_user']}")
            continue
        print(f"  {q['id']:<32} as {q['as_user']:<8} …", end="", flush=True)
        r = run_question(q, args.server, token, cmd, args.timeout)
        print(" ok" if r["exit_code"] == 0 else f" exit {r['exit_code']}")
        results.append(r)

    body = json.dumps({"started_at": started, "kiro_version": kiro_version(cmd[0]), "results": results}).encode()
    req = urllib.request.Request(args.server.rstrip("/") + "/admin/eval/import", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {args.admin_token}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            out = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        print(f"✘ upload failed: HTTP {exc.code} {exc.read()[:300]!r}")
        return 1
    s = out["summary"]
    print(f"\nPass rate {s['pass_rate']} · used tools {s['tool_use_rate']} · retrieval {s['retrieval_hit_rate']} · "
          f"citations {s['citation_accuracy']} · standards {s['standards_hit_rate']} · permissions {s['acl_pass_rate']}")
    for r in out["results"]:
        failed = [k for k, v in r["checks"].items() if not v]
        print(f"  {'PASS' if r['passed'] else 'FAIL'} {r['id']:<32} tools={','.join(r['tools']) or '-'}"
              + (f"  failed: {', '.join(failed)}" if failed else ""))
    print("\nResults are on the console's Quality page.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
