#!/usr/bin/env python3
"""Developer setup for Kiro in VS Code (option B). Standard library only; macOS, Linux, Windows.

  python3 scripts/kiro_setup.py install-template --repo-dir ~/src/payments-svc --repo payments-svc \
          --server https://repo-agent.example.com
      Adds the .kiro/ folder (MCP config, steering, hooks) to a repository. Commit it.

  python3 scripts/kiro_setup.py vscode --token dev-alice-7f3k2
      Installs the ACP Client extension and adds "Kiro Agent" to VS Code user settings.

  python3 scripts/kiro_setup.py doctor --server https://repo-agent.example.com --token dev-alice-7f3k2 \
          --repo-dir ~/src/payments-svc
      Checks everything end to end: kiro-cli, ACP, the knowledge server, the token, the repo pin.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "kiro" / "template" / ".kiro"
ACP_EXTENSION = "formulahendry.acp-client"
OK, WARN, FAIL = "  ✔", "  !", "  ✘"


# ----------------------------------------------------------------------------- helpers

def find_kiro_cli(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).expanduser().exists() else None
    found = shutil.which("kiro-cli")
    if found:
        return found
    for cand in (Path.home() / ".local/bin/kiro-cli", Path("/usr/local/bin/kiro-cli"),
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/kiro-cli/kiro-cli.exe"):
        if cand.exists():
            return str(cand)
    return None


def vscode_settings_path() -> Path:
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library/Application Support/Code/User/settings.json"
    if system == "Windows":
        return Path(os.environ["APPDATA"]) / "Code/User/settings.json"
    return Path.home() / ".config/Code/User/settings.json"


def post_json(url: str, body: dict, token: str | None = None, timeout: int = 20) -> tuple[int, dict | None]:
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except json.JSONDecodeError:
            return exc.code, None


def mcp_call(server: str, token: str, method: str, params: dict | None = None, req_id: int = 1,
             repo: str | None = None) -> tuple[int, dict | None]:
    url = server.rstrip("/") + "/mcp"
    data = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {token}", "X-Client-IDE": "kiro-doctor"}
    if repo:
        headers["X-Repo-Agent-Repos"] = repo
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method="POST"), timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


# ----------------------------------------------------------------------------- commands

def install_template(args) -> int:
    repo_dir = Path(args.repo_dir).expanduser().resolve()
    if not repo_dir.is_dir():
        print(f"{FAIL} {repo_dir} is not a folder")
        return 1
    target = repo_dir / ".kiro"
    server = args.server.rstrip("/")
    for src in TEMPLATE.rglob("*"):
        if src.is_dir():
            continue
        dest = target / src.relative_to(TEMPLATE)
        if dest.exists() and not args.force:
            print(f"{WARN} kept existing {dest.relative_to(repo_dir)} (use --force to overwrite)")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = src.read_text(encoding="utf-8").replace("__REPO_AGENT_URL__", server).replace("__REPO_NAME__", args.repo)
        dest.write_text(text, encoding="utf-8")
        print(f"{OK} wrote {dest.relative_to(repo_dir)}")
    if not server.startswith("https://") and not any(h in server for h in ("localhost", "127.0.0.1")):
        print(f"{WARN} Kiro only accepts plain HTTP for localhost. Use an https:// server URL for shared servers.")
    print("\nCommit the .kiro/ folder so every developer gets the same setup. Tokens are not stored in it.")
    return 0


def vscode(args) -> int:
    kiro = find_kiro_cli(args.kiro_cli)
    if not kiro:
        print(f"{FAIL} kiro-cli not found. Install Kiro CLI, run `kiro-cli login`, or pass --kiro-cli /full/path.")
        return 1
    print(f"{OK} kiro-cli at {kiro}")
    code = shutil.which("code")
    if code:
        res = subprocess.run([code, "--install-extension", ACP_EXTENSION], capture_output=True, text=True)
        print(f"{OK if res.returncode == 0 else WARN} ACP Client extension: {(res.stdout or res.stderr).strip().splitlines()[-1:]}")
    else:
        print(f"{WARN} `code` command not on PATH: install the extension '{ACP_EXTENSION}' from the Extensions view.")

    snippet = json.loads((ROOT / "vscode" / "settings.acp.json").read_text())
    agent = snippet["acp.agents"]["Kiro Agent"]
    agent["command"] = kiro
    agent["env"]["REPO_AGENT_TOKEN"] = args.token
    path = vscode_settings_path()
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except json.JSONDecodeError:
        print(f"{WARN} {path} has comments or trailing commas, so it was not changed. Add this to it by hand:\n")
        print(json.dumps(snippet, indent=2))
        return 0
    agents = current.setdefault("acp.agents", {})
    agents["Kiro Agent"] = agent
    current.setdefault("acp.autoApprovePermissions", "ask")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(".json.bak"))
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    print(f"{OK} added 'Kiro Agent' to {path} (backup: settings.json.bak)")
    print("\nIn VS Code: open the ACP panel (Activity Bar), pick 'Kiro Agent', and ask a question.")
    print("The token sits in your VS Code user settings; treat that file as private.")
    return 0


def _acp_smoke(kiro: str, timeout: float = 20.0) -> tuple[bool, str]:
    """Sends ACP initialize to `kiro-cli acp` and waits for a response line."""
    try:
        proc = subprocess.Popen([kiro, "acp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        return False, str(exc)
    msg = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
           "params": {"protocolVersion": 1, "clientCapabilities": {}}}
    out: list[str] = []

    def read():
        line = proc.stdout.readline()
        out.append(line)
    t = threading.Thread(target=read, daemon=True)
    try:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        t.start()
        t.join(timeout)
    finally:
        proc.kill()
    if not out or not out[0].strip():
        return False, "no answer from `kiro-cli acp` (is Kiro CLI up to date?)"
    try:
        resp = json.loads(out[0])
    except json.JSONDecodeError:
        return False, out[0][:200]
    if "error" in resp:
        return False, json.dumps(resp["error"])[:200]
    methods = (resp.get("result") or {}).get("authMethods") or []
    return True, "initialize ok" + (f"; auth methods offered: {len(methods)} (run `kiro-cli login` if prompted)" if methods else "")


def doctor(args) -> int:
    problems = 0
    print("Kiro CLI")
    kiro = find_kiro_cli(args.kiro_cli)
    if kiro:
        print(f"{OK} found {kiro}")
        ok, detail = _acp_smoke(kiro)
        print(f"{OK if ok else FAIL} ACP: {detail}")
        problems += not ok
    else:
        print(f"{FAIL} kiro-cli not found")
        problems += 1

    print("VS Code")
    path = vscode_settings_path()
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        agent = (settings.get("acp.agents") or {}).get("Kiro Agent")
        if agent:
            print(f"{OK} 'Kiro Agent' configured ({agent.get('command')})")
            if "untrusted" in " ".join(agent.get("args", [])):
                print(f"{FAIL} args contain an untrusted workspace flag: Kiro would skip the MCP server and hooks")
                problems += 1
            if not (agent.get("env") or {}).get("REPO_AGENT_TOKEN") and not os.environ.get("REPO_AGENT_TOKEN"):
                print(f"{WARN} REPO_AGENT_TOKEN is not set for the agent; the MCP header will be empty")
        else:
            print(f"{WARN} no 'Kiro Agent' in {path}; run: python3 scripts/kiro_setup.py vscode --token …")
    except json.JSONDecodeError:
        print(f"{WARN} could not parse {path} (comments?); check 'acp.agents' by hand")

    print("Knowledge server")
    server = args.server.rstrip("/")
    if not server.startswith("https://") and not any(h in server for h in ("localhost", "127.0.0.1")):
        print(f"{FAIL} {server} is plain HTTP and not localhost: Kiro will refuse it. Put HTTPS in front.")
        problems += 1
    try:
        with urllib.request.urlopen(server + "/health", timeout=10) as r:
            print(f"{OK} {server}/health → {r.status}")
    except Exception as exc:
        print(f"{FAIL} cannot reach {server}/health: {exc}")
        return problems + 1
    status, init = mcp_call(server, args.token, "initialize",
                            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "kiro-doctor"}})
    if status == 401:
        print(f"{FAIL} token rejected (401). Check config/users.yaml or your GitLab token.")
        return problems + 1
    if status != 200 or not init or "result" not in init:
        print(f"{FAIL} MCP initialize failed (HTTP {status})")
        return problems + 1
    print(f"{OK} MCP initialize: {init['result']['serverInfo']['name']} {init['result']['serverInfo']['version']}")
    _, tools = mcp_call(server, args.token, "tools/list", req_id=2)
    names = {t["name"] for t in ((tools or {}).get("result") or {}).get("tools", [])}
    need = {"search_code", "find_tests", "standards_for", "repo_overview"}
    print(f"{OK if need <= names else FAIL} tools: {', '.join(sorted(names))}")
    problems += not need <= names

    repo = args.repo
    if args.repo_dir:
        repo_dir = Path(args.repo_dir).expanduser()
        mcp_file = repo_dir / ".kiro/settings/mcp.json"
        print("Repository")
        if mcp_file.exists():
            cfg = json.loads(mcp_file.read_text())
            entry = (cfg.get("mcpServers") or {}).get("repo-knowledge") or {}
            repo = repo or (entry.get("headers") or {}).get("X-Repo-Agent-Repos")
            print(f"{OK} .kiro/settings/mcp.json → {entry.get('url')} (repo pin: {repo})")
            if entry.get("url", "").rstrip("/") != server + "/mcp":
                print(f"{WARN} the repo points at {entry.get('url')}, not {server}/mcp")
        else:
            print(f"{FAIL} {mcp_file} missing; run install-template")
            problems += 1
        for f in ("steering/repo-knowledge.md", "hooks/standards-check.json"):
            p = repo_dir / ".kiro" / f
            print(f"{OK if p.exists() else WARN} .kiro/{f}{'' if p.exists() else ' missing'}")
    if repo:
        _, listing = mcp_call(server, args.token, "tools/call", {"name": "list_repos", "arguments": {}}, req_id=3, repo=repo)
        text = (((listing or {}).get("result") or {}).get("content") or [{}])[0].get("text", "")
        found = f"- {repo}" in text
        print(f"{OK if found else FAIL} '{repo}' is indexed and visible to this token" if found else
              f"{FAIL} '{repo}' is not indexed or not visible to this token")
        problems += not found
        _, std = mcp_call(server, args.token, "tools/call",
                          {"name": "standards_for", "arguments": {"language": "python", "topics": ["sql"]}}, req_id=4)
        ok = not ((std or {}).get("result") or {}).get("isError", True)
        print(f"{OK if ok else FAIL} standards_for answered")
        problems += not ok

    print("\nWorkspace trust: keep the workspace trusted (the default). In an untrusted workspace Kiro skips")
    print("MCP servers from config files and runs no hooks.")
    print(f"\n{'All checks passed.' if not problems else f'{problems} problem(s) found.'}")
    return 1 if problems else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("install-template", help="add .kiro/ to a repository")
    t.add_argument("--repo-dir", required=True)
    t.add_argument("--repo", required=True, help="repo name as in config/sources.yaml")
    t.add_argument("--server", required=True, help="knowledge server base URL, e.g. https://repo-agent.example.com")
    t.add_argument("--force", action="store_true")
    v = sub.add_parser("vscode", help="install the ACP extension and configure 'Kiro Agent'")
    v.add_argument("--token", required=True, help="your Repo Agent token (or GitLab token with IDENTITY_MODE=gitlab)")
    v.add_argument("--kiro-cli")
    d = sub.add_parser("doctor", help="check the whole setup")
    d.add_argument("--server", required=True)
    d.add_argument("--token", default=os.environ.get("REPO_AGENT_TOKEN"), required=not os.environ.get("REPO_AGENT_TOKEN"))
    d.add_argument("--repo-dir")
    d.add_argument("--repo")
    d.add_argument("--kiro-cli")
    args = p.parse_args()
    return {"install-template": install_template, "vscode": vscode, "doctor": doctor}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
