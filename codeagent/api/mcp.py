"""MCP knowledge server (Streamable HTTP transport, stateless, JSON responses).

This is what Kiro (in VS Code via ACP, in the Kiro IDE or headless in Kiro CLI) calls
before it writes code. Everything is read-only and filtered to the calling developer's
access scopes. Tools return code with `repo/path:start-end` locations and standard
clauses with their IDs, so the model can cite them.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import db as D
from ..users import User
from . import events
from .prompting import source_location
from .retrieval import retrieve

SERVER_INFO = {"name": "repo-knowledge", "title": "Repo knowledge", "version": "2.0.0"}
SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
INSTRUCTIONS = (
    "Read-only access to the organisation's indexed GitLab repositories and approved coding standards, "
    "filtered to what the calling developer may see. Before writing or changing code: call standards_for "
    "(or search_standards) for the language and constructs involved, and search_code / find_tests for existing "
    "implementations and test patterns. Follow every returned clause and cite clause IDs (e.g. SCS-5.1). "
    "Cite code as repo/path:start-end. Never invent files, APIs or clauses."
)
_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

TOOLS = [
    {
        "name": "search_code",
        "title": "Search code",
        "description": "Find existing code in the organisation's repositories by meaning or by identifier: functions, "
                       "classes, helpers, patterns to reuse. Call this before writing new code, and whenever the "
                       "question is about how something works or where it is implemented. Returns code snippets "
                       "with repo/path:start-end.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What you are looking for, in plain words or identifiers"},
                "repo": {"type": "string", "description": "Restrict to one repository (defaults to the pinned repo)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
            },
            "required": ["query"],
        },
        "annotations": _RO,
    },
    {
        "name": "find_tests",
        "title": "Find tests",
        "description": "Find existing unit tests for a function, class or file, plus examples of the repo's test "
                       "style. Call this before writing or changing tests and copy the structure, naming and "
                       "fixtures you find.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Symbol (e.g. convert, PostingService) or file path"},
                "repo": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            },
            "required": ["target"],
        },
        "annotations": _RO,
    },
    {
        "name": "standards_for",
        "title": "Standards for",
        "description": "Return the approved coding-standard clauses that apply to a language and the constructs you "
                       "are about to use (e.g. language=python, topics=['sql', 'money', 'testing']). Call this before "
                       "generating or reviewing code, and name the clause IDs you followed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "description": "python, typescript, java, go, sql…"},
                "topics": {"type": "array", "items": {"type": "string"},
                           "description": "Constructs involved: sql, logging, money, input validation, testing, secrets…"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 6},
            },
            "required": ["topics"],
        },
        "annotations": _RO,
    },
    {
        "name": "search_standards",
        "title": "Search standards",
        "description": "Free-text search over the approved coding standards. Use standards_for when you know the "
                       "language and constructs; use this for any other question about the rules.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
            },
            "required": ["query"],
        },
        "annotations": _RO,
    },
    {
        "name": "repo_overview",
        "title": "Repository overview",
        "description": "Summarise a repository: README, folder structure, languages and main classes/functions. Call "
                       "this for broad questions such as 'analyse this repo' or 'how is this project organised'.",
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string", "description": "Defaults to the pinned repo"}},
        },
        "annotations": _RO,
    },
    {
        "name": "get_file",
        "title": "Get file",
        "description": "Return the indexed content of a file (optionally a line range) from a repository, with line "
                       "numbers. Use it to read the full context around a search hit, including files that are "
                       "not open in the editor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "path": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
        "annotations": _RO,
    },
    {
        "name": "list_repos",
        "title": "List repositories",
        "description": "List the indexed repositories the developer can access, with size and freshness.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": _RO,
    },
]

PROMPTS = [
    {
        "name": "generate-tests",
        "title": "Generate tests that follow our standards",
        "description": "Write unit tests for a function, class or file, reusing the repo's test style and the testing clauses.",
        "arguments": [{"name": "target", "description": "Symbol or file path to test", "required": True}],
    },
    {
        "name": "review-against-standards",
        "title": "Review against our coding standards",
        "description": "Check a file or the current change against the approved coding standard and propose fixes.",
        "arguments": [{"name": "target", "description": "File path (repo-relative) or 'current change'", "required": True}],
    },
    {
        "name": "explain-repo",
        "title": "Explain this repository",
        "description": "Architectural overview of a repository: modules, data flow and where key logic lives.",
        "arguments": [{"name": "repo", "description": "Repository name (defaults to the pinned repo)", "required": False}],
    },
]

MAX_FILE_LINES = 400
TEST_PATH_RE = r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$|Tests?\.java$"
_TEST_PATH = re.compile(TEST_PATH_RE, re.I)
README_RE = re.compile(r"^readme(\.md|\.rst|\.txt)?$", re.I)


class ToolError(Exception):
    pass


@dataclass
class Ctx:
    """Per-request context: who is calling, from which client, and which repos are pinned."""
    user: User
    ide: str = "unknown"
    pinned: list[str] = field(default_factory=list)
    database: object = None

    @property
    def db(self):
        return self.database if self.database is not None else D.get_db()

    def repos(self, args: dict) -> list[str] | None:
        if args.get("repo"):
            return [str(args["repo"])]
        return self.pinned or None


def _format_hits(hits: list[dict], empty: str = "No matching results in the repositories you can access.") -> str:
    if not hits:
        return empty
    blocks = []
    for h in hits:
        loc = source_location(h)
        if h["kind"] == "standard":
            blocks.append(f"### {loc} — {h.get('title')} (v{h.get('version', '')})\n{h['text']}")
        else:
            blocks.append(f"### {loc} ({h.get('unit')} {h.get('symbol')})\n```{h['language']}\n{h['text']}\n```")
    return "\n\n".join(blocks)


def _ids(hits: list[dict]) -> list[str]:
    return [h.get("clause") if h["kind"] == "standard" else f"{h['repo']}/{h['path']}" for h in hits]


def _meta(r, repos=None) -> dict:
    return {"sources": len(r.hits), "repos": repos if repos is not None else r.repos, "source_ids": _ids(r.hits),
            "filtered_by_acl": r.filtered_by_acl, "tokens": r.tokens, "timings": r.timings}


def _accessible_repos(ctx: Ctx) -> list[str]:
    return sorted(ctx.db[D.FILES].distinct("repo", {"kind": "code", "access_scope": {"$in": ctx.user.scopes}}))


def _resolve_one_repo(ctx: Ctx, args: dict) -> str:
    repos = ctx.repos(args)
    if repos and len(repos) == 1:
        return repos[0]
    available = _accessible_repos(ctx)
    if len(available) == 1:
        return available[0]
    raise ToolError("Which repository? Pass repo. Repositories you can access: " + (", ".join(available) or "none"))


# ----------------------------------------------------------------------------- tools

def _search_code(ctx: Ctx, args: dict):
    query = str(args.get("query", "")).strip()
    if not query:
        raise ToolError("query is required")
    r = retrieve(query, ctx.user, kinds=["code"], repos=ctx.repos(args), k=int(args.get("limit") or 8), database=ctx.database)
    return _format_hits(r.hits), _meta(r)


def _search_standards(ctx: Ctx, args: dict):
    query = str(args.get("query", "")).strip()
    if not query:
        raise ToolError("query is required")
    r = retrieve(query, ctx.user, kinds=["standard"], k=int(args.get("limit") or 4), database=ctx.database)
    return _format_hits(r.hits, "No matching coding-standard clauses."), _meta(r, [])


def _standards_for(ctx: Ctx, args: dict):
    topics = args.get("topics") or []
    if isinstance(topics, str):
        topics = [topics]
    topics = [str(t).strip() for t in topics if str(t).strip()]
    language = str(args.get("language") or "").strip()
    if not topics and not language:
        raise ToolError("topics (and ideally language) are required")
    query = f"{language} coding rules for: {', '.join(topics)}".strip()
    r = retrieve(query, ctx.user, kinds=["standard"], k=int(args.get("limit") or 6), database=ctx.database)
    head = f"Clauses that apply to {language or 'this code'} ({', '.join(topics)}). Follow them and cite the IDs.\n\n"
    return head + _format_hits(r.hits, "No matching coding-standard clauses."), _meta(r, [])


def _target_pattern(target: str) -> str:
    """'src/fx/rates.py' -> 'rates'; 'PostingService.post_entry' -> 'post_entry'."""
    base = target.strip().rsplit("/", 1)[-1]
    base = re.sub(r"\.(py|ts|tsx|js|jsx|java|go|cs)$", "", base)
    base = base.rsplit(".", 1)[-1]
    return re.escape(base)


def _find_tests(ctx: Ctx, args: dict):
    target = str(args.get("target", "")).strip()
    if not target:
        raise ToolError("target is required")
    limit = int(args.get("limit") or 5)
    repos = ctx.repos(args)
    flt = {"kind": "code", "access_scope": {"$in": ctx.user.scopes},
           "path": {"$regex": TEST_PATH_RE, "$options": "i"},
           "text": {"$regex": _target_pattern(target)}}
    if repos:
        flt["repo"] = {"$in": repos}
    proj = {"embedding": 0, "ident_tokens": 0}
    hits = list(ctx.db[D.CHUNKS].find(flt, proj).limit(limit))
    tokens, timings, hidden = {}, {}, 0
    if not hits:  # semantic fallback, keep only test files
        r = retrieve(f"unit tests for {target}", ctx.user, kinds=["code"], repos=repos, k=20, database=ctx.database)
        hits = [h for h in r.hits if _TEST_PATH.search(h["path"])][:limit]
        tokens, timings, hidden = r.tokens, r.timings, r.filtered_by_acl
    if hits:
        text = f"Existing tests that exercise `{target}`. Reuse their structure, naming and fixtures:\n\n" + _format_hits(hits)
    else:  # show the house style at least
        style_flt = {k: v for k, v in flt.items() if k != "text"}
        style = list(ctx.db[D.CHUNKS].find(style_flt, proj).limit(2))
        text = (f"No existing tests found for `{target}`."
                + ("\nExamples of this repo's test style to follow:\n\n" + _format_hits(style) if style else
                   " No test files are indexed for this repository either."))
        hits = style
    repos_out = sorted({h["repo"] for h in hits})
    return text, {"sources": len(hits), "repos": repos_out, "source_ids": _ids(hits), "filtered_by_acl": hidden,
                  "tokens": tokens, "timings": timings}


def _repo_overview(ctx: Ctx, args: dict):
    repo = _resolve_one_repo(ctx, args)
    files = list(ctx.db[D.FILES].find({"repo": repo, "access_scope": {"$in": ctx.user.scopes}},
                                      {"path": 1, "language": 1, "chunks": 1, "content": 1, "indexed_at": 1}))
    if not files:
        raise ToolError(f"Repository not found or not accessible: {repo}")
    readme = next((f for f in files if README_RE.match(f["path"].rsplit("/", 1)[-1]) and "/" not in f["path"]), None)
    langs = Counter(f.get("language") or "other" for f in files)
    dirs: dict[str, list[str]] = defaultdict(list)
    for f in sorted(files, key=lambda x: x["path"]):
        top = f["path"].split("/", 1)[0] if "/" in f["path"] else "."
        dirs[top].append(f["path"])
    symbols = list(ctx.db[D.CHUNKS].find({"repo": repo, "kind": "code", "access_scope": {"$in": ctx.user.scopes},
                                          "unit": {"$in": ["class", "function", "type"]}},
                                         {"path": 1, "symbol": 1, "unit": 1, "start_line": 1, "end_line": 1}).limit(300))
    by_path: dict[str, list[str]] = defaultdict(list)
    for s in symbols:
        if not _TEST_PATH.search(s["path"]):
            by_path[s["path"]].append(f"{s['symbol']} ({s['unit']}, {s['start_line']}-{s['end_line']})")
    out = [f"# {repo}", f"{len(files)} files · languages: " + ", ".join(f"{k} {v}" for k, v in langs.most_common())]
    if readme and readme.get("content"):
        out += ["", f"## README ({repo}/{readme['path']})", readme["content"][:4000]]
    out += ["", "## Structure"]
    for top, paths in dirs.items():
        shown = paths[:15]
        out.append(f"- {top}/ ({len(paths)} files): " + ", ".join(p.split('/', 1)[-1] if top != '.' else p for p in shown)
                   + (" …" if len(paths) > len(shown) else ""))
    if by_path:
        out += ["", "## Main classes and functions"]
        for path, syms in list(by_path.items())[:40]:
            out.append(f"- {repo}/{path}: " + "; ".join(syms[:8]))
    out += ["", "Use get_file or search_code to read any of these in full."]
    return "\n".join(out), {"sources": len(files), "repos": [repo], "filtered_by_acl": 0}


def _get_file(ctx: Ctx, args: dict):
    path = str(args.get("path") or "").strip().lstrip("/")
    if not path:
        raise ToolError("path is required")
    repo = _resolve_one_repo(ctx, args)
    doc = ctx.db[D.FILES].find_one({"repo": repo, "path": path, "access_scope": {"$in": ctx.user.scopes}})
    if not doc or doc.get("content") is None:
        raise ToolError(f"File not found or not accessible: {repo}/{path}")
    lines = doc["content"].splitlines()
    start = max(1, int(args.get("start_line") or 1))
    end = min(len(lines), int(args.get("end_line") or start + MAX_FILE_LINES - 1), start + MAX_FILE_LINES - 1)
    body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
    more = f"\n… {len(lines) - end} more lines" if end < len(lines) else ""
    header = f"{repo}/{path}:{start}-{end} ({doc.get('language')}, {len(lines)} lines)"
    return f"{header}\n```\n{body}\n```{more}", {"sources": 1, "repos": [repo], "source_ids": [f"{repo}/{path}"],
                                                  "filtered_by_acl": 0}


def _list_repos(ctx: Ctx, args: dict):
    rows = list(ctx.db[D.FILES].aggregate([
        {"$match": {"kind": "code", "access_scope": {"$in": ctx.user.scopes}}},
        {"$group": {"_id": "$repo", "files": {"$sum": 1}, "chunks": {"$sum": "$chunks"},
                    "indexed_at": {"$max": "$indexed_at"}}},
        {"$sort": {"_id": 1}},
    ]))
    if not rows:
        return "No repositories are indexed for your access scopes.", {"sources": 0, "repos": []}
    pinned = set(ctx.pinned)
    text = "\n".join(f"- {r['_id']}{' (pinned)' if r['_id'] in pinned else ''}: {r['files']} files, {r['chunks']} chunks, "
                     f"last indexed {r['indexed_at']:%Y-%m-%d %H:%M} UTC" for r in rows)
    return text, {"sources": 0, "repos": [r["_id"] for r in rows]}


HANDLERS = {
    "search_code": _search_code, "find_tests": _find_tests, "standards_for": _standards_for,
    "search_standards": _search_standards, "repo_overview": _repo_overview, "get_file": _get_file,
    "list_repos": _list_repos,
}


def call_tool(name: str, args: dict, ctx_or_user, database=None) -> tuple[str, dict]:
    ctx = ctx_or_user if isinstance(ctx_or_user, Ctx) else Ctx(user=ctx_or_user, database=database)
    handler = HANDLERS.get(name)
    if handler is None:
        raise ToolError(f"Unknown tool: {name}")
    return handler(ctx, args or {})


# ----------------------------------------------------------------------------- prompts

def get_prompt(name: str, args: dict, ctx: Ctx) -> dict:
    args = args or {}
    if name == "generate-tests":
        target = args.get("target") or "the selected code"
        text = (f"Write unit tests for {target}.\n"
                f"1. Call search_code to read the implementation of {target}.\n"
                f"2. Call find_tests with target={target!r} and copy the structure, naming and fixtures you find.\n"
                "3. Call standards_for with the language and topics ['testing'] plus anything the code touches "
                "(money, sql, logging…).\n"
                "4. Cover the happy path, boundary values and at least one failure case.\n"
                "5. Show the tests as a diff with the file path, and list the clause IDs you followed and the files "
                "you based them on (repo/path:lines).")
        desc = f"Generate tests for {target}"
    elif name == "review-against-standards":
        target = args.get("target") or "the current change"
        text = (f"Review {target} against our approved coding standards.\n"
                "1. Read it (get_file for a repository path, or the open editor / diff).\n"
                "2. Identify the language and the constructs used (SQL, logging, money, input handling, secrets, "
                "frontend rendering, tests…) and call standards_for with them.\n"
                "3. List each violation as: clause ID, file:line, what is wrong, minimal fix.\n"
                "4. If nothing violates a clause, say so explicitly. Do not apply changes without approval.")
        desc = f"Review {target} against the coding standards"
    elif name == "explain-repo":
        repo = args.get("repo") or (ctx.pinned[0] if ctx.pinned else "")
        text = (f"Explain the {repo or 'current'} repository.\n"
                f"1. Call repo_overview{f' with repo={repo!r}' if repo else ''}.\n"
                "2. Use search_code / get_file to confirm how the main flows work.\n"
                "3. Describe the modules, the main data flow, where validation and persistence happen, and any "
                "coding-standard risks you notice. Cite repo/path:lines.")
        desc = f"Explain {repo or 'the repository'}"
    else:
        raise ToolError(f"Unknown prompt: {name}")
    return {"description": desc, "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


# ----------------------------------------------------------------------------- protocol

def _result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _ide_from_client_info(params: dict, fallback: str) -> str:
    name = str((params.get("clientInfo") or {}).get("name") or "").lower()
    if "kiro" in name:
        return "kiro"
    return fallback


def handle(message: dict, ctx_or_user, ide: str = "unknown", database=None) -> dict | None:
    """Handles one JSON-RPC message. Returns None for notifications."""
    ctx = ctx_or_user if isinstance(ctx_or_user, Ctx) else Ctx(user=ctx_or_user, ide=ide, database=database)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method = message.get("method")
    req_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        instructions = INSTRUCTIONS + (f" Default repository: {', '.join(ctx.pinned)}." if ctx.pinned else "")
        return _result(req_id, {"protocolVersion": version,
                                "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                                "serverInfo": SERVER_INFO, "instructions": instructions})
    if method and method.startswith("notifications/"):
        return None
    if method == "ping":
        return _result(req_id, {})
    if method == "tools/list":
        return _result(req_id, {"tools": TOOLS})
    if method == "prompts/list":
        return _result(req_id, {"prompts": PROMPTS})
    if method == "prompts/get":
        try:
            return _result(req_id, get_prompt(params.get("name"), params.get("arguments") or {}, ctx))
        except ToolError as exc:
            return _error(req_id, -32602, str(exc))
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        started = time.perf_counter()
        meta: dict = {}
        error = None
        try:
            text, meta = call_tool(name, args, ctx)
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        except ToolError as exc:
            error = str(exc)
            result = {"content": [{"type": "text", "text": error}], "isError": True}
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {str(exc)[:200]}"
            result = {"content": [{"type": "text", "text": f"Tool failed: {error}"}], "isError": True}
        _record(ctx, name, started, meta, error)
        return _result(req_id, result)
    if is_notification:
        return None
    return _error(req_id, -32601, f"Method not found: {method}")


def _record(ctx: Ctx, tool: str, started: float, meta: dict, error: str | None) -> None:
    user = ctx.user
    tokens = meta.get("tokens") or {}
    timings = meta.get("timings") or {}
    repos = meta.get("repos") or []
    embed_t, rerank_t = tokens.get("voyage_embed", 0), tokens.get("voyage_rerank", 0)
    searching = tool in ("search_code", "search_standards", "standards_for", "find_tests")
    events.record({
        "ts": datetime.now(timezone.utc),
        "meta": {"user": user.user, "name": user.name, "team": user.team, "action": f"mcp:{tool}",
                 "repo": repos[0] if repos else (ctx.pinned[0] if ctx.pinned else None),
                 "ide": ctx.ide, "channel": "eval" if ctx.ide == "kiro-eval" else "mcp", "model": None,
                 "synthetic": False},
        "status": "error" if error else "ok",
        "error": error,
        "latency_ms": {"total": int((time.perf_counter() - started) * 1000), "embed": timings.get("embed", 0),
                       "search": timings.get("search", 0), "rerank": timings.get("rerank", 0), "llm": 0, "ttft": None},
        "tokens": {"openai_in": 0, "openai_out": 0, "voyage_embed": embed_t, "voyage_rerank": rerank_t},
        "cost_usd": round(events.voyage_cost(embed_t, rerank_t), 6),
        "cost": {"openai": 0.0, "voyage": round(events.voyage_cost(embed_t, rerank_t), 6)},
        "sources": meta.get("sources", 0),
        "repos": repos,
        "source_ids": (meta.get("source_ids") or [])[:20],
        "pinned": ctx.pinned,
        "no_context": searching and meta.get("sources", 0) == 0,
        "filtered_by_acl": meta.get("filtered_by_acl", 0),
        "cited": 0, "invalid_citations": 0, "tool_calls": False, "response_chars": 0,
    }, ctx.database)


def handle_body(raw: bytes, ctx_or_user, ide: str = "unknown", database=None, pinned: list[str] | None = None):
    """Returns (status, payload). Supports single messages and (legacy) batches."""
    ctx = ctx_or_user if isinstance(ctx_or_user, Ctx) else Ctx(user=ctx_or_user, ide=ide, pinned=pinned or [],
                                                                database=database)
    try:
        body = json.loads(raw or b"null")
    except json.JSONDecodeError:
        return 400, _error(None, -32700, "Parse error")
    messages = body if isinstance(body, list) else [body]
    for m in messages:  # Kiro identifies itself in clientInfo when no header says so
        if isinstance(m, dict) and m.get("method") == "initialize" and ctx.ide == "unknown":
            ctx.ide = _ide_from_client_info(m.get("params") or {}, ctx.ide)
    if isinstance(body, list):
        out = [r for r in (handle(m, ctx) for m in body) if r is not None]
        return (200, out) if out else (202, None)
    response = handle(body, ctx)
    return (202, None) if response is None else (200, response)
