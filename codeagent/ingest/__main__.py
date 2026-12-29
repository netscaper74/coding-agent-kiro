"""One-off sync from the command line (the long-running service is codeagent.sync.app).

    python -m codeagent.ingest                       # all repos and standards
    python -m codeagent.ingest --repo payments-svc   # one repo (repeatable)
    python -m codeagent.ingest --full                # ignore the last synced commit, rescan
"""
from __future__ import annotations

import argparse
import logging
import sys

from .. import db as D
from ..indexes import ensure_collections, ensure_search_indexes
from .pipeline import run_once


def main() -> None:
    parser = argparse.ArgumentParser(description="Index repositories and coding standards into MongoDB Atlas")
    parser.add_argument("--repo", action="append", help="repo or standard name from config/sources.yaml (repeatable)")
    parser.add_argument("--full", action="store_true", help="full rescan instead of diff since last synced commit")
    parser.add_argument("--once", action="store_true", help="accepted for compatibility; this command always runs once")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s ingest %(levelname)s %(message)s")

    database = D.get_db()
    ensure_collections(database)
    ensure_search_indexes(database, wait=False)
    run = run_once(database, only=args.repo, trigger="cli", force_full=args.full)
    ensure_search_indexes(database, wait=True, timeout=600)
    logging.getLogger("ingest").info("Done: ok=%s embed_tokens=%d", run["ok"], run["embed_tokens"])
    sys.exit(0 if run["ok"] else 1)


if __name__ == "__main__":
    main()
