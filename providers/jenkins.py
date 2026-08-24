"""Jenkins provider: result of a job's last build.

Config keys:
  base_url  required, e.g. "https://jenkins.example.com"
  job       required, slash-separated path: "my-job", "folder/my-job", or a
            multibranch branch job like "my-pipeline/main"
  username  Jenkins user for API access (paired with an API token)
  insecure  optional, true to accept self-signed certificates
  token / token_cmd / token_file / token_env — a Jenkins API token (default
  env JENKINS_TOKEN / JENKINS_API_TOKEN)
"""

PROVIDER = "jenkins"

RESULT_MAP = {
    "SUCCESS": "success",
    "FAILURE": "failed",
    "UNSTABLE": "warning",
    "ABORTED": "canceled",
    "NOT_BUILT": "unknown",
}

TREE = "result,building,timestamp,duration,url,fullDisplayName,number"


def fetch(source, ctx):
    base = str(source.get("base_url", "")).rstrip("/")
    job = str(source.get("job", "")).strip().strip("/")
    if not base or not job:
        raise ctx.Fail('needs base_url = "https://…" and job = "folder/name"')
    insecure = bool(source.get("insecure"))

    headers = {}
    token = ctx.token(source, "JENKINS_TOKEN", "JENKINS_API_TOKEN")
    username = str(source.get("username", "")).strip()
    if token:
        if not username:
            raise ctx.Fail("a token also needs username = …")
        headers["Authorization"] = ctx.basic_auth(username, token)

    segments = [part for part in job.split("/") if part and part != "job"]
    job_path = "/".join(f"job/{ctx.quote(part)}" for part in segments)
    job_url = f"{base}/{job_path}"

    build = ctx.get_json(
        f"{job_url}/lastBuild/api/json?tree={TREE}", headers=headers, insecure=insecure
    )
    if build.get("building"):
        status = "running"
    else:
        result = build.get("result")
        status = RESULT_MAP.get(str(result), "unknown") if result else "pending"

    started_ms = build.get("timestamp") or 0
    duration_ms = build.get("duration") or 0
    finished_at = None
    if started_ms and not build.get("building"):
        finished_at = int((started_ms + duration_ms) / 1000)

    detail = str(build.get("fullDisplayName") or "")
    if not detail and build.get("number"):
        detail = f"#{build['number']}"
    return {
        "status": status,
        "key": job,
        "label": job,
        "detail": detail,
        "branch": str(source.get("branch", "")),
        "url": build.get("url") or job_url,
        "finished_at": finished_at,
    }
