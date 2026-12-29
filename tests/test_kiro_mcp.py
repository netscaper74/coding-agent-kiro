"""MCP knowledge server features used by Kiro: new tools, prompts, repo pinning, client tagging."""
from datetime import datetime, timezone

import pytest

from codeagent.api import events, mcp, retrieval
from codeagent.users import get_user

ALICE = None


@pytest.fixture
def ctx(fake_db, monkeypatch):
    recorded = []
    monkeypatch.setattr(events, "record", lambda e, database=None: recorded.append(e))
    calls = []

    def fake_retrieve(query, user, kinds=None, repos=None, k=8, database=None):
        calls.append({"query": query, "kinds": kinds, "repos": repos, "k": k})
        hit = {"_id": "s1", "kind": "standard", "repo": "ACME-SCS", "path": "x.md", "clause": "SCS-6.1",
               "title": "Tests for changed behaviour", "version": "2026.1", "text": "Every public function…",
               "start_line": 1, "end_line": 3, "language": "markdown"} if kinds == ["standard"] else \
              {"_id": "c1", "kind": "code", "repo": "payments-svc", "path": "src/fx/rates.py", "start_line": 21,
               "end_line": 24, "language": "python", "symbol": "convert", "unit": "function", "text": "def convert(): …"}
        return retrieval.Retrieval([hit], {"embed": 1}, {"voyage_embed": 3, "voyage_rerank": 5}, 0, query)

    monkeypatch.setattr(mcp, "retrieve", fake_retrieve)
    now = datetime.now(timezone.utc)
    fake_db["files"].docs += [
        {"repo": "payments-svc", "path": "README.md", "kind": "code", "language": "markdown", "chunks": 1,
         "access_scope": ["group:finance"], "content": "# payments-svc\nDouble-entry ledger.", "indexed_at": now},
        {"repo": "payments-svc", "path": "src/fx/rates.py", "kind": "code", "language": "python", "chunks": 2,
         "access_scope": ["group:finance"], "content": "def convert():\n    pass\n", "indexed_at": now},
        {"repo": "payments-svc", "path": "tests/test_validation.py", "kind": "code", "language": "python", "chunks": 3,
         "access_scope": ["group:finance"], "content": "def test_x(): pass", "indexed_at": now},
        {"repo": "web-portal", "path": "src/api/client.ts", "kind": "code", "language": "typescript", "chunks": 1,
         "access_scope": ["group:engineering"], "content": "export {}", "indexed_at": now},
    ]
    fake_db["chunks"].docs += [
        {"_id": "t1", "kind": "code", "repo": "payments-svc", "path": "tests/test_validation.py", "language": "python",
         "symbol": "test_validate_entry_unbalanced_raises", "unit": "function", "start_line": 20, "end_line": 24,
         "text": "def test_validate_entry_unbalanced_raises():\n    validate_entry(...)", "access_scope": ["group:finance"]},
        {"_id": "c9", "kind": "code", "repo": "payments-svc", "path": "src/fx/rates.py", "language": "python",
         "symbol": "convert", "unit": "function", "start_line": 21, "end_line": 24, "text": "def convert():",
         "access_scope": ["group:finance"]},
    ]
    alice = get_user("alice")
    return {"ctx": mcp.Ctx(user=alice, ide="kiro", pinned=["payments-svc"], database=fake_db),
            "calls": calls, "events": recorded, "db": fake_db}


def call(c, name, args):
    return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, c["ctx"])


def test_search_code_uses_pinned_repo_unless_overridden(ctx):
    call(ctx, "search_code", {"query": "currency conversion"})
    assert ctx["calls"][-1]["repos"] == ["payments-svc"]
    call(ctx, "search_code", {"query": "retry", "repo": "web-portal"})
    assert ctx["calls"][-1]["repos"] == ["web-portal"]
    ev = ctx["events"][-1]
    assert ev["meta"]["ide"] == "kiro" and ev["meta"]["channel"] == "mcp" and ev["source_ids"] == ["payments-svc/src/fx/rates.py"]


def test_find_tests_matches_test_files_by_symbol(ctx):
    res = call(ctx, "find_tests", {"target": "validate_entry"})["result"]
    text = res["content"][0]["text"]
    assert not res["isError"] and "payments-svc/tests/test_validation.py:20-24" in text
    assert "src/fx/rates.py" not in text  # not a test file
    assert ctx["events"][-1]["source_ids"] == ["payments-svc/tests/test_validation.py"]


def test_find_tests_falls_back_to_house_style(ctx):
    text = call(ctx, "find_tests", {"target": "src/fx/rates.py"})["result"]["content"][0]["text"]
    assert "No existing tests found" in text and "test_validate_entry_unbalanced_raises" in text


def test_standards_for_queries_standards_only(ctx):
    text = call(ctx, "standards_for", {"language": "python", "topics": ["testing", "money"]})["result"]["content"][0]["text"]
    assert ctx["calls"][-1]["kinds"] == ["standard"] and "testing, money" in ctx["calls"][-1]["query"]
    assert "SCS-6.1" in text and "cite the IDs" in text


def test_repo_overview(ctx):
    text = call(ctx, "repo_overview", {})["result"]["content"][0]["text"]
    assert text.startswith("# payments-svc") and "Double-entry ledger" in text and "src/ (1 files)" in text
    assert "convert (function, 21-24)" in text


def test_repo_overview_respects_permissions(ctx):
    bob_ctx = mcp.Ctx(user=get_user("bob"), pinned=[], database=ctx["db"])
    res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "repo_overview", "arguments": {"repo": "payments-svc"}}}, bob_ctx)["result"]
    assert res["isError"] and "not accessible" in res["content"][0]["text"]


def test_get_file_defaults_to_pinned_repo(ctx):
    text = call(ctx, "get_file", {"path": "src/fx/rates.py"})["result"]["content"][0]["text"]
    assert text.startswith("payments-svc/src/fx/rates.py:1-2")


def test_prompts(ctx):
    init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, ctx["ctx"])["result"]
    assert "prompts" in init["capabilities"] and "Default repository: payments-svc" in init["instructions"]
    names = {p["name"] for p in mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "prompts/list"}, ctx["ctx"])["result"]["prompts"]}
    assert names == {"generate-tests", "review-against-standards", "explain-repo"}
    msg = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "prompts/get",
                      "params": {"name": "generate-tests", "arguments": {"target": "convert"}}}, ctx["ctx"])["result"]
    assert "find_tests" in msg["messages"][0]["content"]["text"]
    bad = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "prompts/get", "params": {"name": "nope"}}, ctx["ctx"])
    assert bad["error"]["code"] == -32602


def test_client_info_tags_kiro_and_eval_channel(ctx, fake_db):
    import json
    c = mcp.Ctx(user=get_user("alice"), database=fake_db)
    mcp.handle_body(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"clientInfo": {"name": "Kiro CLI"}}}).encode(), c)
    assert c.ide == "kiro"
    e = mcp.Ctx(user=get_user("alice"), ide="kiro-eval", database=fake_db)
    call({"ctx": e}, "search_code", {"query": "x"})
    assert ctx["events"][-1]["meta"]["channel"] == "eval"
