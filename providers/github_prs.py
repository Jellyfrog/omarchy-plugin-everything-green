"""GitHub pull requests provider: one rollup row for a user's open PRs.

Answers "are my pull requests green?" the way the rest of the widget answers
"is master green?" — as a single row whose status is the worst check status
across every PR the configured search matches.

One row, not one per PR: a source produces exactly one row here, and a red PR
is worth the same glance as a red pipeline. The row names the offender in its
``detail`` and links straight to it, which is the actionable part.

One request, not one per PR. The REST API cannot do this: a search result
carries neither the head SHA nor any check status, so statuses would cost a
lookup and a status call for every PR found. The GraphQL API returns every PR
*with* its ``statusCheckRollup`` in a single query, for a single rate-limit
point, no matter how many PRs come back. That is why this is the one bundled
provider that POSTs — and so the only one that cannot use the ETag cache.
Give the source its own ``refresh_interval_sec``; the row cache is all it has.

Config keys:
  user            GitHub login whose open PRs to watch. Required unless
                  ``query`` is set.
  query           A raw GitHub search query, used verbatim in place of the one
                  built from ``user``. The escape hatch: "review-requested:me",
                  an org filter, closed PRs. ``include_drafts`` does not apply
                  to it — put the filters you want in the query.
  limit           How many PRs to inspect, default 20, clamped to 50. The
                  rollup only needs the worst one, so this is about bounding
                  the response, not about coverage.
  include_drafts  Count draft PRs too (default false: a red draft is usually
                  not yet actionable).
  base_url        For GitHub Enterprise (default https://api.github.com).
  auth            "auto" (default). There is no "none": see below.
  token / token_cmd / token_file / token_env — see README "Tokens"

Auth resolution mirrors the ``github`` provider: explicit token config, then
GITHUB_TOKEN / GH_TOKEN, then a logged-in ``gh`` CLI. Unlike that provider
there is no anonymous fallback, because the GraphQL API has none — a source
that cannot resolve a token fails with that as its message rather than a 401.
"""

from urllib.parse import urlparse

PROVIDER = "github-prs"
ALIASES = ("github-pull-requests", "gh-prs")

API_VERSION = "2022-11-28"
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

# GitHub rolls every check and commit status on a PR's head into one state.
# A PR with no checks at all has no rollup, which is "unknown", not "failed".
ROLLUP_MAP = {
    "SUCCESS": "success",
    "FAILURE": "failed",
    "ERROR": "failed",
    "PENDING": "pending",
    "EXPECTED": "pending",
}

# The ladder Model.js's verdict() applies across rows, applied here across the
# PRs inside one row, so one red PR in a source reads exactly like one red
# source on the board. Note the tail: "success" outranks "unknown", so a green
# PR next to a check-less one rolls up green. This is not STATUS_ORDER and not
# collect.STATUSES; neither of those is this ordering.
WORST_FIRST = ("failed", "warning", "running", "pending", "success", "unknown")

# How the rollup reads in the detail line when it is not all green.
STATUS_WORD = {
    "failed": "failing",
    "warning": "needs attention",
    "running": "running",
    "pending": "pending",
    "unknown": "unchecked",
}

# The search string travels as a variable, never interpolated into the query
# source, so a config-supplied `query` stays data.
QUERY = """query($q: String!, $n: Int!) {
  search(query: $q, type: ISSUE, first: $n) {
    nodes {
      ... on PullRequest {
        number
        url
        updatedAt
        repository { nameWithOwner }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}"""


def graphql_url(base: str) -> str:
    """The GraphQL endpoint for a REST base. github.com hangs it off the API
    host; Enterprise puts it at /api/graphql, beside /api/v3 rather than
    under it."""
    base = base.rstrip("/")
    if base.endswith("/api/v3"):
        return base[: -len("/v3")] + "/graphql"
    return base + "/graphql"


def web_base(base: str) -> str:
    """The browser-facing origin for a REST base, for links we build ourselves
    (every link that comes from the API is used as sent)."""
    parsed = urlparse(base)
    if (parsed.hostname or "") == "api.github.com":
        return "https://github.com"
    if not parsed.scheme or not parsed.netloc:
        return "https://github.com"
    return f"{parsed.scheme}://{parsed.netloc}"


def clamp_limit(value) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, limit))


def rollup_status(node: dict) -> str:
    commits = ((node.get("commits") or {}).get("nodes")) or []
    commit = (commits[0] or {}).get("commit") if commits else None
    rollup = (commit or {}).get("statusCheckRollup") or {}
    return ROLLUP_MAP.get(str(rollup.get("state") or ""), "unknown")


def worst_status(statuses) -> str:
    for status in WORST_FIRST:
        if status in statuses:
            return status
    return "unknown"


def first_error(errors) -> str:
    """GraphQL reports failure as HTTP 200 with an errors array — the one
    failure shape no other provider here has to think about."""
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and item.get("message"):
                return str(item["message"])
    return "the API rejected the query"


def fetch(source, ctx):
    base = str(source.get("base_url", "https://api.github.com")).rstrip("/")
    user = str(source.get("user", "")).strip().lstrip("@")
    raw_query = str(source.get("query", "")).strip()
    if not raw_query and not user:
        raise ctx.Fail('needs user = "login" (or an explicit query = "...")')

    if raw_query:
        query = raw_query
    else:
        query = f"is:pr is:open author:{user} sort:updated-desc"
        if not source.get("include_drafts", False):
            query += " -is:draft"

    token = None
    if str(source.get("auth", "auto")).strip().lower() != "none":
        token = ctx.token(source, "GITHUB_TOKEN", "GH_TOKEN")
        if not token:
            hostname = urlparse(base).hostname or "github.com"
            if hostname == "api.github.com":
                hostname = "github.com"
            token = ctx.cli_token(["gh", "auth", "token", "--hostname", hostname])
    if not token:
        raise ctx.Fail("needs a token: the GraphQL API has no anonymous access")

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "Authorization": f"Bearer {token}",
    }
    payload = {
        "query": QUERY,
        "variables": {"q": query, "n": clamp_limit(source.get("limit"))},
    }
    data = ctx.post_json(graphql_url(base), payload, headers=headers)
    if data.get("errors"):
        raise ctx.Fail(f"GraphQL: {first_error(data['errors'])}")

    search = ((data.get("data") or {}).get("search")) or {}
    # A node that is not a PullRequest matches no fragment and arrives empty,
    # which a hand-written `query` can produce.
    nodes = [
        node
        for node in (search.get("nodes") or [])
        if isinstance(node, dict) and node.get("url")
    ]

    key = f"prs:{user or query}"
    label = f"PRs {user}" if user else "PRs"
    search_url = (
        f"{web_base(base)}/search?q={ctx.quote(query)}&type=pullrequests"
    )
    if not nodes:
        return {
            "status": "unknown",
            "key": key,
            "label": label,
            "detail": "no open pull requests",
            "url": search_url,
        }

    statuses = [rollup_status(node) for node in nodes]
    overall = worst_status(statuses)
    total = len(nodes)
    counted = f"{total} open PR" + ("" if total == 1 else "s")

    if overall == "success":
        return {
            "status": overall,
            "key": key,
            "label": label,
            "detail": f"{counted} · all green",
            "url": search_url,
            "finished_at": newest(nodes, ctx),
        }

    culprit = nodes[statuses.index(overall)]
    repo = str((culprit.get("repository") or {}).get("nameWithOwner") or "")
    ref = f"{repo}#{culprit.get('number')}" if repo else f"PR #{culprit.get('number')}"
    return {
        "status": overall,
        "key": key,
        "label": label,
        "detail": f"{counted} · {ref} {STATUS_WORD.get(overall, overall)}",
        "url": culprit.get("url") or search_url,
        "finished_at": newest(nodes, ctx),
    }


def newest(nodes, ctx):
    """The most recent update across the PRs — the row's "as of"."""
    stamps = [ctx.iso_to_epoch(node.get("updatedAt")) for node in nodes]
    stamps = [stamp for stamp in stamps if stamp]
    return max(stamps) if stamps else None
