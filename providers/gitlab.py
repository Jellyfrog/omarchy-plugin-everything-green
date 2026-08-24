"""GitLab CI provider: latest pipeline of a project.

Works with gitlab.com and self-hosted instances (set ``base_url``).

Config keys:
  project   required, "group/name" path or numeric project id
  branch    optional, only look at pipelines for this ref
  base_url  optional (default https://gitlab.com)
  auth      optional, "auto" (default) or "none" to force anonymous access
  token / token_cmd / token_file / token_env — a personal access token with
  ``read_api`` scope; needed for private projects (default env GITLAB_TOKEN)

Auth resolution with "auto": explicit token config, then the GITLAB_TOKEN
environment variable, then a logged-in ``glab`` CLI (``glab config get
token``), then anonymous.
"""

from urllib.parse import urlparse

PROVIDER = "gitlab"
ALIASES = ("gitlab-ci",)

STATUS_MAP = {
    "success": "success",
    "failed": "failed",
    "canceled": "canceled",
    "canceling": "canceled",
    "skipped": "unknown",
    "manual": "warning",
    "running": "running",
    "created": "pending",
    "pending": "pending",
    "preparing": "pending",
    "scheduled": "pending",
    "waiting_for_resource": "pending",
    "waiting_for_callback": "pending",
}


def fetch(source, ctx):
    project = str(source.get("project", "")).strip().strip("/")
    if not project:
        raise ctx.Fail('needs project = "group/name" or a numeric id')
    base = str(source.get("base_url", "https://gitlab.com")).rstrip("/")
    branch = str(source.get("branch", "")).strip()
    insecure = bool(source.get("insecure"))

    headers = {}
    token = None
    if str(source.get("auth", "auto")).strip().lower() != "none":
        token = ctx.token(source, "GITLAB_TOKEN")
        if not token:
            hostname = urlparse(base).hostname or "gitlab.com"
            token = ctx.cli_token(["glab", "config", "get", "token", "-h", hostname])
    if token:
        headers["PRIVATE-TOKEN"] = token

    url = f"{base}/api/v4/projects/{ctx.quote(project)}/pipelines?per_page=1"
    if branch:
        url += f"&ref={ctx.quote(branch)}"

    pipelines = ctx.get_json(url, headers=headers, insecure=insecure)
    if not isinstance(pipelines, list):
        raise ctx.Fail("unexpected response (is base_url a GitLab instance?)")

    key = project + (f"@{branch}" if branch else "")
    if not pipelines:
        return {
            "status": "unknown",
            "key": key,
            "label": project,
            "detail": "no pipelines yet",
            "branch": branch,
            "url": f"{base}/{project}/-/pipelines" if "/" in project else base,
        }

    pipeline = pipelines[0]
    detail = f"#{pipeline.get('id', '?')}"
    if pipeline.get("name"):
        detail = f"{pipeline['name']} {detail}"
    if pipeline.get("source"):
        detail += f" · {pipeline['source']}"
    return {
        "status": STATUS_MAP.get(str(pipeline.get("status", "")), "unknown"),
        "key": key,
        "label": project,
        "detail": detail,
        "branch": branch,
        "url": pipeline.get("web_url") or "",
        "finished_at": ctx.iso_to_epoch(pipeline.get("updated_at")),
    }
