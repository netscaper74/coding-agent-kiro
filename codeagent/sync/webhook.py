"""GitLab push webhook: verify it and work out which configured sources it concerns."""
from __future__ import annotations

import hmac

ZERO_SHA = "0" * 40


def verify(secret: str, header_token: str | None) -> bool:
    """GitLab sends the configured secret verbatim in X-Gitlab-Token."""
    return bool(secret) and hmac.compare_digest(secret.encode(), (header_token or "").encode())


def _project_keys(cfg: dict) -> set[str]:
    keys = {str(cfg.get("project", "")).strip().lower()} | {str(a).strip().lower() for a in cfg.get("webhook_aliases", [])}
    return {k for k in keys if k}


def match(payload: dict, sources_cfg: dict) -> tuple[list[str], str]:
    """Returns (names of repos/standards to sync, reason). Empty list means ignore the event."""
    kind = payload.get("object_kind") or payload.get("event_name")
    if kind not in ("push", "tag_push"):
        return [], f"ignored event {kind!r}"
    if kind == "tag_push":
        return [], "ignored tag push"
    if payload.get("after") == ZERO_SHA:
        return [], "branch deleted"
    project = payload.get("project") or {}
    ids = {str(payload.get("project_id", "")), str(project.get("id", "")),
           str(project.get("path_with_namespace", "")).lower()} - {""}
    ref = payload.get("ref", "")
    branch = ref.removeprefix("refs/heads/")
    default_branch = project.get("default_branch") or "main"

    names = []
    for cfg in list(sources_cfg.get("repos", [])) + list(sources_cfg.get("standards", [])):
        if cfg.get("source") != "gitlab" and not cfg.get("webhook_aliases"):
            continue
        if not (_project_keys(cfg) & ids):
            continue
        wanted = cfg.get("branch") or default_branch
        if branch == wanted:
            names.append(cfg.get("id") or cfg["name"])
    if not names:
        return [], f"no configured source for {project.get('path_with_namespace') or ids} on branch {branch!r}"
    return names, f"push to {branch} ({str(payload.get('after', ''))[:10]})"
