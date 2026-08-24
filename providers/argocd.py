"""Argo CD provider: health and sync status of an application.

Config keys:
  server    required, e.g. "https://argocd.example.com"
  app       required, the application name
  insecure  optional, true to accept self-signed certificates
  token / token_cmd / token_file / token_env — an Argo CD API token (JWT for
  a local account or project role; default env ARGOCD_TOKEN /
  ARGOCD_AUTH_TOKEN)
"""

PROVIDER = "argocd"
ALIASES = ("argo", "argo-cd")

HEALTH_MAP = {
    "Healthy": "success",
    "Progressing": "running",
    "Degraded": "failed",
    "Missing": "failed",
    "Suspended": "warning",
    "Unknown": "unknown",
}


def fetch(source, ctx):
    server = str(source.get("server", "")).rstrip("/")
    app = str(source.get("app", "")).strip()
    if not server or not app:
        raise ctx.Fail('needs server = "https://…" and app = "name"')
    insecure = bool(source.get("insecure"))

    headers = {}
    token = ctx.token(source, "ARGOCD_TOKEN", "ARGOCD_AUTH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = ctx.get_json(
        f"{server}/api/v1/applications/{ctx.quote(app)}",
        headers=headers,
        insecure=insecure,
    )
    app_status = data.get("status") or {}
    health = str((app_status.get("health") or {}).get("status") or "Unknown")
    sync = str((app_status.get("sync") or {}).get("status") or "Unknown")
    operation = app_status.get("operationState") or {}
    phase = str(operation.get("phase") or "")

    # A sync operation in flight or failed outranks the (possibly stale)
    # health status; otherwise Healthy is only fully green when also Synced.
    if phase in ("Failed", "Error"):
        status = "failed"
    elif phase == "Running":
        status = "running"
    else:
        status = HEALTH_MAP.get(health, "unknown")
        if status == "success" and sync != "Synced":
            status = "warning"

    return {
        "status": status,
        "key": app,
        "label": app,
        "detail": f"{health} · {sync}",
        "branch": "",
        "url": f"{server}/applications/{ctx.quote(app)}",
        "finished_at": ctx.iso_to_epoch(
            operation.get("finishedAt") or app_status.get("reconciledAt")
        ),
    }
