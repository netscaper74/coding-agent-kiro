"""Sync service: GitLab webhook receiver + incremental ingest + safety-net poll.

    POST /hooks/gitlab   GitLab push webhook (X-Gitlab-Token must match GITLAB_WEBHOOK_SECRET)
    POST /sync           manual / CI trigger, admin token:  /sync?repo=payments-svc  (&full=1)
    GET  /sync/status    queue, running sync, recent runs, per-repo state (admin token)
    GET  /health
"""
from __future__ import annotations

import contextlib
import json
import logging

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import db as D
from ..indexes import ensure_collections, ensure_search_indexes
from ..settings import get_settings
from ..users import bearer, resolve_token
from . import webhook
from .worker import SyncWorker

log = logging.getLogger("sync")


class JSON(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(content, default=str).encode()


def _run(only, trigger):
    from ..ingest.pipeline import run_once
    force_full = trigger == "manual-full"
    return run_once(D.get_db(), only=only, trigger="manual" if force_full else trigger, force_full=force_full)


worker = SyncWorker(_run, after_first_run=lambda: ensure_search_indexes(D.get_db(), wait=True, timeout=600))


async def gitlab_hook(request: Request):
    settings = get_settings()
    if not settings.gitlab_webhook_secret:
        return JSON({"ok": False, "error": "GITLAB_WEBHOOK_SECRET is not configured"}, status_code=503)
    if not webhook.verify(settings.gitlab_webhook_secret, request.headers.get("x-gitlab-token")):
        return JSON({"ok": False, "error": "invalid token"}, status_code=401)
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSON({"ok": False, "error": "body must be JSON"}, status_code=400)
    names, reason = webhook.match(payload, settings.yaml("sources.yaml"))
    if names:
        worker.enqueue(names, "webhook")
        log.info("Webhook: %s -> sync %s", reason, ", ".join(names))
    else:
        log.info("Webhook ignored: %s", reason)
    # GitLab only needs a fast 2xx; the sync runs in the background.
    return JSON({"ok": True, "queued": names, "reason": reason}, status_code=202 if names else 200)


async def _admin(request: Request):
    user = await run_in_threadpool(resolve_token, bearer(request.headers))
    return user if user and user.is_admin else None


async def manual_sync(request: Request):
    if not await _admin(request):
        return JSON({"ok": False, "error": "admin token required"}, status_code=401)
    repos = [r for r in request.query_params.getlist("repo") if r] or None
    full = request.query_params.get("full") in ("1", "true", "yes")
    worker.enqueue(repos, "manual-full" if full else "manual")
    return JSON({"ok": True, "queued": repos or "all", "full": full}, status_code=202)


async def status(request: Request):
    if not await _admin(request):
        return JSON({"ok": False, "error": "admin token required"}, status_code=401)
    state = await run_in_threadpool(lambda: list(D.get_db()[D.SYNC_STATE].find().sort("_id", 1)))
    return JSON({"running": worker.running, "pending": worker.pending(), "recent": list(worker.history),
                 "repos": state})


async def health(request: Request):
    return JSON({"ok": True})


@contextlib.asynccontextmanager
async def lifespan(app):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s sync %(levelname)s %(message)s")
    try:
        await run_in_threadpool(ensure_collections)
        await run_in_threadpool(lambda: ensure_search_indexes(D.get_db(), wait=False))
    except Exception as exc:
        log.error("Could not prepare Atlas (check MONGODB_URI / network access list): %s", exc)
    worker.start()
    worker.enqueue(None, "startup")
    worker.start_poll(get_settings().ingest_interval_seconds)
    if not get_settings().gitlab_webhook_secret:
        log.warning("GITLAB_WEBHOOK_SECRET not set: /hooks/gitlab is disabled, relying on the poll only")
    yield


app = Starlette(routes=[
    Route("/hooks/gitlab", gitlab_hook, methods=["POST"]),
    Route("/sync", manual_sync, methods=["POST"]),
    Route("/sync/status", status),
    Route("/health", health),
], lifespan=lifespan)
