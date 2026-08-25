#!/usr/bin/env python3
"""Collect one JSON snapshot of CI/CD statuses from every configured source.

No third-party dependencies. Runs on a timer from the Omarchy shell, so it
must always print exactly one JSON object to stdout and exit 0 — errors are
reported inside the snapshot, never as a crash.

Providers are plugins: every ``*.py`` file in this plugin's ``providers/``
directory (and in ``~/.config/everything-green/providers/``) is loaded and
registered under its ``PROVIDER`` name. See ``providers/github.py``
for the contract, or the "Writing a provider" section of the README.

Snapshot shape:
    {
      "ok": true,
      "generatedAt": 1755550000,
      "configPath": "/home/user/.config/everything-green/config.toml",
      "configHint": "",                    # human hint when config is missing/broken
      "providers": ["argocd", "github", ...],
      "pollIntervalSec": 0,                # tick the config asks for, 0 = widget setting
      "sources": [
        {
          "id": "github:owner/repo@main",
          "provider": "github",
          "label": "owner/repo",
          "status": "success",             # see STATUSES below
          "detail": "CI #142 · push",
          "branch": "main",
          "url": "https://github.com/...",
          "finishedAt": 1755549000,        # epoch seconds or null
          "error": null                    # message when status == "error"
        }
      ]
    }
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import importlib.util
import json
import math
import os
import re
import selectors
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Normalized status vocabulary every provider must map into. "error" is
# reserved for the collector itself (fetch/config failures).
STATUSES = (
    "success",  # last run finished green
    "failed",  # last run finished red
    "warning",  # needs attention: unstable, manual gate, out of sync, ...
    "running",  # a run is in flight
    "pending",  # queued / created / waiting to start
    "canceled",  # aborted or canceled
    "unknown",  # no runs yet, or the provider could not tell
    "error",  # the collector could not fetch this source
)

# Worst first: how N statuses roll up into one, for any provider whose source
# aggregates several results into a single row. The same ladder Model.js's
# verdict() applies across rows, so one red result inside a row reads exactly
# like one red row on the board — success outranks unknown at the tail, so a
# green result beside an unknowable one rolls up green.
WORST_FIRST = ("failed", "warning", "running", "pending", "success", "unknown")

APP = "everything-green"
PLUGIN_DIR = Path(__file__).resolve().parent
USER_AGENT = "everything-green-omarchy-plugin"
MIN_REFRESH_SEC = 15  # a faster tick only burns rate limit
MAX_REFRESH_SEC = 3600

# Hard caps on everything a remote server, a cache file, or a configured
# command can make us allocate. Timeouts alone do not bound memory: a socket
# timeout only limits the gap between two chunks, so a host that drips bytes
# forever never trips one while the buffer grows without end.
# Sizes are set from what the APIs actually send: the fattest real response
# seen is a GitHub workflow run at ~15 KiB, and an Argo CD application with
# many resources is the only thing that gets near six figures.
#
# An entry nothing has revalidated in CACHE_TTL_SEC belongs to a source that
# is gone: cache keys are a hash of url+auth, so every config edit strands
# one. Re-fetching a live entry that expired costs a single full response.
MAX_RESPONSE_BYTES = 256 * 1024  # buffered per HTTP response
MAX_CACHED_BODY_BYTES = 64 * 1024  # persisted per ETag cache entry
MAX_CACHE_ENTRIES = 200  # kept per cache file, ETag and row caches alike
CACHE_TTL_SEC = 24 * 3600  # kept since an entry was last used
CACHE_TOUCH_SEC = 3600  # a 304 re-stamps an entry at most this often
MAX_CONFIG_BYTES = 4 * 1024 * 1024  # parsed per config file
MAX_SECRET_BYTES = 64 * 1024  # token_cmd output / token_file
MAX_SOURCES = 200  # [[sources]] entries watched
READ_CHUNK_BYTES = 64 * 1024

# The read-back cap must sit above what a full cache file can legitimately
# hold — every entry at its body cap plus ~1 KiB of etag/ts/JSON framing —
# or the tightest cap silently defeats the cache. Derived (with 2x slack)
# rather than asserted, so no tweak to one cap can desynchronize the others.
MAX_CACHE_FILE_BYTES = 2 * MAX_CACHE_ENTRIES * (MAX_CACHED_BODY_BYTES + 1024)

# Caps on what a fetched response is allowed to *become*. MAX_RESPONSE_BYTES
# bounds one fetch; these bound the snapshot, which is a different problem:
# the collector exits after a tick, but the shell holds the parsed snapshot
# for the whole session, so 200 rows carrying a 256 KiB detail each is tens of
# megabytes resident until logout. The sizes are what the panel can actually
# show on one line, with room for the longest real values seen (a Jenkins
# fullDisplayName, a GitLab pipeline name).
MAX_LABEL_BYTES = 120
MAX_DETAIL_BYTES = 240  # also the cap on an error message
MAX_BRANCH_BYTES = 120
MAX_ID_BYTES = 200
MAX_PROVIDER_BYTES = 64
MAX_URL_BYTES = 1024  # well past any real CI permalink
MAX_HINT_BYTES = 400
MAX_EPOCH_SEC = 4102444800  # 2100-01-01; past this it is not a timestamp

# How much of an over-long value clean_text looks at. Every cap above is a few
# hundred bytes, so a field needing more than this much input to produce its
# capped result is already being truncated. Without it a 256 KiB response
# field would be collapsed and re-allocated in full just to keep 240 bytes of
# it — ~3 ms a field, which 200 sources turn into seconds of the tick budget.
MAX_CLEAN_INPUT_CHARS = 8 * 1024

# What MAX_SOURCES fully populated rows can weigh, with 2x slack for JSON
# framing and key names. Derived from the field caps rather than asserted,
# exactly like MAX_CACHE_FILE_BYTES above. Nothing enforces this at runtime:
# the field caps bound it by construction, and SnapshotSizeTest holds the
# derivation to that promise. It is the documented total, not a check.
MAX_ROW_BYTES = (
    MAX_ID_BYTES
    + MAX_PROVIDER_BYTES
    + MAX_LABEL_BYTES
    + MAX_DETAIL_BYTES * 2  # detail and error
    + MAX_BRANCH_BYTES
    + MAX_URL_BYTES
)
MAX_SNAPSHOT_BYTES = 2 * (
    MAX_SOURCES * (MAX_ROW_BYTES + 256) + MAX_HINT_BYTES + 4096
)


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def default_config_path() -> Path:
    env = os.environ.get("EVERYTHING_GREEN_CONFIG", "")
    if env:
        return Path(env).expanduser()
    base = config_home() / APP
    toml_path = base / "config.toml"
    json_path = base / "config.json"
    if not toml_path.exists() and json_path.exists():
        return json_path
    return toml_path


def cache_dir() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and Path(runtime).is_dir():
        return Path(runtime) / APP
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP


def iso_to_epoch(value) -> int | None:
    """Parse an ISO-8601 timestamp (GitHub/GitLab/Argo style) to epoch seconds."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def clean_text(value, limit: int) -> str:
    """Coerce ``value`` to a single-line string of at most ``limit`` UTF-8
    bytes. One owner for every string a source contributes to the snapshot.

    The panel renders these with textFormat: Text.PlainText, which disables
    markup but not line breaks, so a remote name carrying a newline would
    still grow its row and push the panel around. split() collapses every
    whitespace character to one space, and an over-long result is cut on a
    character boundary and marked with an ellipsis.

    The encode is "replace" because a "\\ud800" escape in a JSON response
    decodes to a lone surrogate, which strict UTF-8 refuses; a rendering
    question this is not, but an uncaught exception here would be.

    Only the first MAX_CLEAN_INPUT_CHARS are considered: what follows cannot
    survive the cap anyway. The one thing this gives up is a value that hides
    real text behind thousands of characters of whitespace, which then loses
    the text instead of the whitespace."""
    if value is None:
        return ""
    text = " ".join(str(value)[:MAX_CLEAN_INPUT_CHARS].split())
    if len(text) <= limit and text.isascii():
        return text  # the common case: one byte per character, nothing to cap
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= limit:
        return text
    # "…" is 3 bytes, so the marked result is never over the limit. "ignore"
    # drops the partial character the byte cut may have left behind.
    return encoded[: max(0, limit - 3)].decode("utf-8", "ignore") + "…"


# The same rule as Model.js safeUrl, deliberately character for character.
# \Z rather than $, which in Python would also match before a trailing
# newline; [^\s/] after the slashes is what rejects an empty host.
SAFE_URL_RE = re.compile(r"https?://[^\s/][^\s]*\Z", re.IGNORECASE)


def safe_url(value) -> str:
    """The row URL, or "" when it is not something the panel may hand to
    ``omarchy-launch-browser``. That launcher forwards its argument to the
    browser as argv, so an unchecked value is both a scheme problem
    ("javascript:", "file:", "data:" would be opened as written) and an argv
    one (a leading "-" would be read as a browser flag). Requiring an http(s)
    prefix answers both at once.

    Length is a reject, not a truncate: a cut URL is a different URL, and
    shortening one would quietly point the click somewhere else."""
    text = str(value)
    # Characters first: a string cannot encode to fewer bytes than it has
    # characters, so this rejects the same set without copying 256 KiB into a
    # bytes object to measure it. What survives is short enough to encode.
    if len(text) > MAX_URL_BYTES or len(text.encode("utf-8", "replace")) > MAX_URL_BYTES:
        return ""
    return text if SAFE_URL_RE.match(text) else ""


def epoch_seconds(value) -> int | None:
    """A ``finishedAt`` the panel can safely do arithmetic on, or None. The
    bundled providers all go through ``iso_to_epoch``, but the field is a
    provider-supplied slot and a third-party plugin may return anything."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 < value < MAX_EPOCH_SEC:
        return None
    return int(value)


class ProviderFail(Exception):
    """A clean, user-facing provider failure ("authentication failed", ...)."""


def drain_capped(next_chunk, limit: int, overflow: Exception) -> bytes:
    """Accumulate chunks from ``next_chunk()`` until it returns b"", raising
    ``overflow`` once more than ``limit`` bytes have arrived. One owner for
    the size accounting; callers differ only in how they wait for a chunk and
    in what an overflow is called."""
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = next_chunk()
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            raise overflow


def read_capped(stream, limit: int, deadline: float) -> bytes:
    """Read a response body of at most ``limit`` bytes, taking no longer than
    ``deadline``. Raises ProviderFail rather than returning a truncated body:
    a half-read JSON document is not something a provider should interpret.
    read1() returns what has arrived instead of blocking for a full buffer,
    which is what lets the deadline be checked between chunks at all."""

    def next_chunk() -> bytes:
        if time.monotonic() > deadline:
            raise ProviderFail("response did not finish in time")
        return stream.read1(READ_CHUNK_BYTES)

    return drain_capped(
        next_chunk,
        limit,
        ProviderFail(f"response is larger than {limit // 1024} KiB"),
    )


def run_capped(argv: list, timeout: float, limit: int) -> tuple[int, str]:
    """Run ``argv`` under both a wall-clock deadline and a cap on how much of
    its output we buffer, and return (exit code, stdout). The child gets its
    own process group so a shell that spawns helpers is killed with them.
    stderr is discarded: it is the most likely place for a secret to leak.
    Every failure is an OSError or a SubprocessError (overflow included, like
    the deadline's TimeoutExpired), so callers catch exactly those two."""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
    ) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)

                def next_chunk() -> bytes:
                    left = deadline - time.monotonic()
                    # A silent child never becomes readable, so the wait needs
                    # its own deadline: unlike a socket, a pipe has no timeout.
                    if left <= 0 or not selector.select(left):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    return proc.stdout.read1(READ_CHUNK_BYTES)

                out = drain_capped(
                    next_chunk,
                    limit,
                    # A neutral exception: this utility does not know who is
                    # calling. The boundary that runs the command turns it
                    # into a ProviderFail with its own framing.
                    subprocess.SubprocessError(
                        f"command wrote more than {limit // 1024} KiB"
                    ),
                )
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        finally:
            # start_new_session made the child its own group leader, so this
            # takes any helpers it spawned with it. Popen.__exit__ reaps.
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
    return code, out.decode("utf-8", "replace")


def read_file_capped(path, limit: int) -> bytes | None:
    """Read a whole file of at most ``limit`` bytes, or None when it is
    bigger. OSError escapes: every caller reports that its own way.
    ``read(n)`` allocates all ``n`` bytes up front, so a regular file is
    read at its fstat size instead of the cap: the caps are MiBs, the files
    are KiBs. Anything unsized (a pipe via token_file) gets the plain capped
    read, and a file that grew past its stat counts as unreadable."""
    with open(path, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raw = handle.read(limit + 1)
            return None if len(raw) > limit else raw
        if info.st_size > limit:
            return None
        raw = handle.read(info.st_size + 1)
    return None if len(raw) > info.st_size else raw


def refresh_interval(value, default: int = 0) -> int:
    """Normalize a ``refresh_interval_sec`` setting. 0 (the default) means
    "fetch on every tick"; anything else is clamped to 15s..1h. Garbage falls
    back to ``default`` rather than raising: config is user input.

    ``default`` is returned as-is, so it must already be validated — a value
    that comes from anywhere untrusted (a provider module's
    DEFAULT_REFRESH_SEC included) goes through this function once on its own
    before it may serve as another call's fallback."""
    if value is None:
        return default
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return default
    if seconds <= 0:
        return 0
    return max(MIN_REFRESH_SEC, min(MAX_REFRESH_SEC, seconds))


def entry_age(entry: dict, now: int) -> int:
    """Seconds since a cache entry was last stamped. A missing or junk
    ``ts`` counts as epoch 0, i.e. maximally old."""
    return now - int(entry.get("ts") or 0)


def trim_entries(entries: dict) -> dict:
    """Drop what a cache does not need: entries past the TTL, then the oldest
    of what remains until MAX_CACHE_ENTRIES fit. Applied on load as well as on
    save, so a file that grew elsewhere — or filled up with keys whose source
    was edited away — is never held in full."""
    now = int(time.time())
    fresh = [
        (key, value)
        for key, value in entries.items()
        if isinstance(value, dict) and entry_age(value, now) <= CACHE_TTL_SEC
    ]
    if len(fresh) == len(entries) and len(fresh) <= MAX_CACHE_ENTRIES:
        return entries  # the common case: nothing to drop, nothing to rebuild
    fresh.sort(key=lambda kv: entry_age(kv[1], now))  # youngest first
    return dict(fresh[:MAX_CACHE_ENTRIES])


def save_json_cache(path: Path, entries: dict):
    """Write a cache file atomically, trimmed to what a cache may hold.
    Never raises: a cache we cannot write is a cache we do without."""
    entries = trim_entries(entries)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries))
        tmp.replace(path)
    except OSError:
        pass


def read_json_cache(path: Path) -> dict:
    """Our own cache file, but still parsed defensively: it lives in a
    world-writable runtime dir, an oversized one is discarded rather than
    read, and what survives is trimmed the same way writing it would."""
    try:
        raw = read_file_capped(path, MAX_CACHE_FILE_BYTES)
        if raw is None:
            return {}
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return trim_entries(data)


class JsonCache:
    """A dict of ``{key: {..., "ts": epoch}}`` behind a JSON file, trimmed to
    MAX_CACHE_ENTRIES and the TTL both coming in and going out. Subclasses
    decide what an entry holds and how its key is derived."""

    def __init__(self, path: Path, enabled: bool = True):
        self.path = path
        self.enabled = enabled
        self.dirty = False
        self.entries: dict = read_json_cache(path) if enabled else {}

    def save(self):
        if not self.enabled or not self.dirty:
            return
        save_json_cache(self.path, self.entries)

    def touch(self, key: str):
        """Mark an entry as still in use. The TTL measures time since last
        *use*, not last write — an entry that revalidates happily every
        minute must not be dropped once a day anyway. Re-stamped at most once
        per CACHE_TOUCH_SEC: dirtying the cache on every use would rewrite
        the whole file each tick just to move timestamps, and hourly
        precision is plenty against a 24h TTL."""
        entry = self.entries.get(key)
        if not isinstance(entry, dict):
            return
        now = int(time.time())
        if entry_age(entry, now) >= CACHE_TOUCH_SEC:
            entry["ts"] = now
            self.dirty = True


class HttpCache(JsonCache):
    """Tiny ETag cache so polling every minute stays cheap and rate-limit
    friendly (a GitHub 304 does not count against the API quota)."""

    def key(self, url: str, auth: str) -> str:
        return hashlib.sha256(f"{url}\n{auth}".encode()).hexdigest()

    def get(self, key: str):
        entry = self.entries.get(key)
        return entry if isinstance(entry, dict) and "etag" in entry else None

    def put(self, key: str, etag: str, body: str, size: int):
        """Store a response body for later 304s. The per-entry size cap and
        the disabled case live here as cache invariants, not caller
        conventions: one fat source is simply not worth an entry in the
        shared file. ``size`` is the body's length in bytes, which the
        caller already knows from the wire — checking the cap must not cost
        a re-encode of every response."""
        if not self.enabled or size > MAX_CACHED_BODY_BYTES:
            return
        self.entries[key] = {"etag": etag, "body": body, "ts": int(time.time())}
        self.dirty = True


class RowCache(JsonCache):
    """Remembers the last good row per source, so a source that sets its own
    ``refresh_interval_sec`` is re-fetched only when it comes due. Error rows
    are never stored: a failure retries on the very next tick."""

    @staticmethod
    def key(source: dict) -> str:
        """Identify a source by its whole config, so editing any key (the
        interval included) invalidates the entry instead of serving a row
        that answers a different question."""
        payload = json.dumps(source, sort_keys=True, default=str)
        return hashlib.sha256(payload.encode()).hexdigest()

    def fresh_row(self, key: str, interval: int, now: int):
        """The cached row for ``key`` while it is younger than ``interval``."""
        entry = self.entries.get(key)
        if interval <= 0 or not isinstance(entry, dict):
            return None
        row = entry.get("row")
        if not isinstance(row, dict):
            return None
        age = entry_age(entry, now)
        return row if 0 <= age < interval else None

    def put(self, key: str, row: dict, now: int):
        entry = {"row": row, "ts": now}
        # The same per-entry cap HttpCache.put enforces: the read-back cap on
        # the shared file is derived from it, so no subclass may store an
        # entry that could break that premise.
        if not self.enabled or len(json.dumps(entry)) > MAX_CACHED_BODY_BYTES:
            return
        self.entries[key] = entry
        self.dirty = True


class Context:
    """What a provider gets to work with. Keeps providers tiny: they build a
    URL + headers, call ``get_json``, and map the response to a status."""

    Fail = ProviderFail
    quote = staticmethod(lambda text: urllib.parse.quote(str(text), safe=""))
    iso_to_epoch = staticmethod(iso_to_epoch)

    @staticmethod
    def worst_status(statuses) -> str:
        """Roll several normalized statuses into the one worst of them, on
        the same ladder the shell uses to summarize the whole board."""
        for status in WORST_FIRST:
            if status in statuses:
                return status
        return "unknown"

    def __init__(self, timeout: float, cache: HttpCache):
        self.timeout = timeout
        self._cache = cache
        # One lock per memo: each is held across a run_capped call (so a
        # command runs once, not per thread), and a slow token_cmd must not
        # also block every worker waiting on a CLI token.
        self._token_cmd_results: dict = {}
        self._token_cmd_lock = threading.Lock()
        self._cli_token_results: dict = {}
        self._cli_token_lock = threading.Lock()

    # -- secrets ----------------------------------------------------------
    def token(self, source: dict, *env_names: str) -> str | None:
        """Resolve a secret for a source: inline ``token``, then ``token_cmd``,
        ``token_file``, ``token_env``, then any of the provider's default
        environment variable names."""
        inline = source.get("token")
        if inline:
            return str(inline).strip()
        cmd = source.get("token_cmd")
        if cmd:
            with self._token_cmd_lock:
                if cmd not in self._token_cmd_results:
                    try:
                        code, out = run_capped(
                            ["bash", "-lc", cmd], self.timeout, MAX_SECRET_BYTES
                        )
                        if code != 0:
                            raise ProviderFail(f"token_cmd failed (exit {code})")
                        self._token_cmd_results[cmd] = out.strip()
                    except (OSError, subprocess.SubprocessError) as error:
                        raise ProviderFail(f"token_cmd failed: {error}") from error
                return self._token_cmd_results[cmd] or None
        token_file = source.get("token_file")
        if token_file:
            try:
                raw = read_file_capped(Path(token_file).expanduser(), MAX_SECRET_BYTES)
            except OSError as error:
                raise ProviderFail(f"could not read token_file: {error}") from error
            if raw is None:
                raise ProviderFail("token_file is too big to hold a token")
            return raw.decode("utf-8", "replace").strip() or None
        names = [source.get("token_env")] + list(env_names)
        for name in names:
            # No cap: an env value is already resident in this process.
            if name and os.environ.get(name):
                return os.environ[name].strip()
        return None

    def cli_token(self, argv: list) -> str | None:
        """Best-effort token from a locally authenticated CLI, e.g.
        ``["gh", "auth", "token"]``. Returns None when the binary is missing,
        not logged in, or fails in any way — never raises — so providers can
        fall through to anonymous access. Results are cached per run."""
        key = tuple(str(part) for part in argv)
        with self._cli_token_lock:
            if key not in self._cli_token_results:
                token = None
                if key and shutil.which(key[0]):
                    try:
                        code, out = run_capped(
                            list(key), self.timeout, MAX_SECRET_BYTES
                        )
                        output = out.strip()
                        if code == 0 and output:
                            token = output.splitlines()[0].strip() or None
                    except (OSError, subprocess.SubprocessError):
                        token = None
                self._cli_token_results[key] = token
            return self._cli_token_results[key]

    @staticmethod
    def basic_auth(username: str, secret: str) -> str:
        raw = f"{username}:{secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    # -- http -------------------------------------------------------------
    @staticmethod
    def _headers(headers: dict | None) -> dict:
        headers = dict(headers or {})
        headers.setdefault("Accept", "application/json")
        headers.setdefault("User-Agent", USER_AGENT)
        return headers

    def get_json(self, url: str, headers: dict | None = None, insecure: bool = False):
        """GET ``url`` and decode JSON, with transparent ETag revalidation.
        Raises ProviderFail with a short, token-free message on any error."""
        headers = self._headers(headers)
        cache_key = self._cache.key(
            url, headers.get("Authorization", "") or headers.get("PRIVATE-TOKEN", "")
        )
        request = urllib.request.Request(url, headers=headers)
        return self._send(request, insecure, cache_key)

    def post_json(
        self,
        url: str,
        payload,
        headers: dict | None = None,
        insecure: bool = False,
    ):
        """POST ``payload`` as JSON and decode the JSON reply. Shares the
        timeout, the response cap and the token-free errors of ``get_json``.

        The ETag cache is skipped because it has nothing to offer here: the
        APIs that need POST at all (GraphQL) do not send ETags, so there is
        never anything to revalidate. A POST therefore costs a full response
        every time — which is why a provider built on this declares a
        DEFAULT_REFRESH_SEC and leans on the row cache instead."""
        headers = self._headers(headers)
        headers.setdefault("Content-Type", "application/json")
        try:
            body = json.dumps(payload).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise ProviderFail(f"could not encode the request body: {error}") from error
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        return self._send(request, insecure)

    def _send(
        self,
        request: urllib.request.Request,
        insecure: bool,
        cache_key: str | None = None,
    ):
        """Send one prepared request and decode the JSON body. Passing a
        ``cache_key`` opts into the whole ETag protocol — the If-None-Match
        header, storage, and 304 replay live here; without one nothing is
        read from or written to the cache."""
        cached = self._cache.get(cache_key) if cache_key else None
        if cached:
            request.add_header("If-None-Match", cached["etag"])
        ssl_context = ssl._create_unverified_context() if insecure else None
        # One deadline covers the whole request: connect, headers and body
        # share the timeout, so a slow server cannot stretch one request to
        # twice the budget.
        started = time.monotonic()
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout, context=ssl_context
            ) as response:
                raw = read_capped(response, MAX_RESPONSE_BYTES, started + self.timeout)
                body = raw.decode("utf-8", "replace")
                etag = response.headers.get("ETag")
                if cache_key and etag:
                    self._cache.put(cache_key, etag, body, size=len(raw))
        except urllib.error.HTTPError as error:
            error.close()  # an HTTPError is an open response: leaks the socket
            if error.code == 304 and cached:
                body = cached["body"]
                self._cache.touch(cache_key)
            else:
                raise ProviderFail(self._http_error_message(error)) from error
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, ssl.SSLError):
                raise ProviderFail(
                    "TLS verification failed (set insecure = true for "
                    "self-signed certificates)"
                ) from error
            raise ProviderFail(f"network error: {reason}") from error
        except TimeoutError as error:
            raise ProviderFail(f"timed out after {self.timeout:.0f}s") from error

        try:
            return json.loads(body)
        except ValueError as error:
            raise ProviderFail("response was not valid JSON") from error

    @staticmethod
    def _http_error_message(error: urllib.error.HTTPError) -> str:
        if error.code in (401, 403):
            hint = "check the token"
            try:  # GitHub rate limits also arrive as 403
                if error.headers.get("X-RateLimit-Remaining") == "0":
                    hint = "API rate limit exhausted; configure a token"
            except AttributeError:
                pass
            return f"authentication failed (HTTP {error.code}; {hint})"
        if error.code == 404:
            return "not found (HTTP 404; check the source and token scopes)"
        return f"HTTP {error.code}"


# -- provider registry -----------------------------------------------------


def canonical_names(registry: dict) -> list[str]:
    """The sorted, deduplicated canonical provider names of a registry."""
    return sorted(
        {str(getattr(module, "PROVIDER", name)) for name, module in registry.items()}
    )


def provider_dirs(extra: list[str]) -> list[Path]:
    dirs = [PLUGIN_DIR / "providers", config_home() / APP / "providers"]
    dirs += [Path(path).expanduser() for path in extra]
    return dirs


def load_providers(extra_dirs: list[str]):
    """Load provider plugins. Later directories win, so a user provider in
    ~/.config/everything-green/providers/ overrides a bundled one."""
    registry: dict = {}
    errors: list[str] = []
    for directory in provider_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith("_"):
                continue
            name = path.stem.replace("_", "-")
            try:
                spec = importlib.util.spec_from_file_location(
                    f"everything_green_providers.{path.stem}", path
                )
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception as error:  # a broken plugin must not kill the bar
                errors.append(f"provider {path.name}: {error}")
                continue
            if not callable(getattr(module, "fetch", None)):
                errors.append(f"provider {path.name}: no fetch() function")
                continue
            canonical = str(getattr(module, "PROVIDER", name)) or name
            registry[canonical] = module
            for alias in getattr(module, "ALIASES", ()) or ():
                registry.setdefault(str(alias), module)
    return registry, errors


# -- config ----------------------------------------------------------------


def load_config(path: Path):
    """Return (config dict, hint string). A missing or broken config never
    raises: the widget shows the hint instead."""
    if not path.exists():
        return {}, (
            f"No config at {path} — copy config.example.toml from the "
            "plugin folder there and list your pipelines."
        )
    try:
        raw = read_file_capped(path, MAX_CONFIG_BYTES)
        if raw is None:
            return {}, (
                f"{path.name} is larger than "
                f"{MAX_CONFIG_BYTES // 1024} KiB — refusing to parse it."
            )
        if path.suffix == ".json":
            return json.loads(raw) or {}, ""
        try:
            import tomllib
        except ImportError:
            return {}, (
                "Python ≥ 3.11 is required for TOML configs — "
                "use a config.json instead."
            )
        return tomllib.loads(raw.decode("utf-8")) or {}, ""
    except (OSError, ValueError) as error:
        return {}, f"Could not read {path.name}: {error}"


def merged_sources(config: dict) -> list[dict]:
    """Apply the global and [providers.<name>] defaults under each [[sources]]
    entry. Precedence, narrowest first: source > [providers.<name>] > global.
    Purely a merge: disabled and malformed entries are dropped here, and the
    MAX_SOURCES cap is the caller's policy to apply on the result."""
    provider_defaults = config.get("providers") or {}
    global_interval = config.get("refresh_interval_sec")
    sources: list[dict] = []
    for entry in config.get("sources") or []:
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        provider = str(entry.get("provider", "")).strip()
        defaults = provider_defaults.get(provider) or {}
        merged = {**defaults, **entry} if isinstance(defaults, dict) else dict(entry)
        merged["provider"] = provider
        if "refresh_interval_sec" not in merged and global_interval is not None:
            merged["refresh_interval_sec"] = global_interval
        sources.append(merged)
    return sources


# -- collection ------------------------------------------------------------


def source_key_hint(source: dict, index: int) -> str:
    """Best-effort stable identity for a source when its provider could not
    supply one (error rows). Mirrors the ``key`` conventions of the bundled
    providers so a source keeps one id whether the fetch works or fails."""
    for field in ("repo", "project", "app", "job", "user", "query", "server", "base_url"):
        value = str(source.get(field) or "").strip().strip("/")
        if value:
            branch = str(source.get("branch") or "").strip()
            return value + (f"@{branch}" if branch else "")
    return str(index)


def normalize_row(row: dict) -> dict:
    """The one gate every row passes on its way into the snapshot. Rebuilds
    the row from exactly the nine documented keys — so nothing a provider
    invented, and nothing an older collector left in the row cache, rides
    along — with every string capped and flattened to one line.

    Applied at row construction rather than only before printing, so the row
    cache stores what the panel would render and a cached hit needs no
    second opinion."""
    status = str(row.get("status") or "unknown")
    if status not in STATUSES:
        status = "unknown"
    error = row.get("error")
    return {
        "id": clean_text(row.get("id"), MAX_ID_BYTES),
        "provider": clean_text(row.get("provider") or "?", MAX_PROVIDER_BYTES),
        "label": clean_text(row.get("label"), MAX_LABEL_BYTES),
        "status": status,
        "detail": clean_text(row.get("detail"), MAX_DETAIL_BYTES),
        "branch": clean_text(row.get("branch"), MAX_BRANCH_BYTES),
        "url": safe_url(row.get("url")),
        "finishedAt": epoch_seconds(row.get("finishedAt")),
        "error": clean_text(error, MAX_DETAIL_BYTES) if error else None,
    }


def error_row(source: dict, index: int, message: str) -> dict:
    provider = source.get("provider") or "?"
    hint = source_key_hint(source, index)
    label = str(source.get("label") or "")
    if not label:
        label = hint if hint != str(index) else provider
    return normalize_row(
        {
            "id": source.get("id") or f"{provider}:{hint}",
            "provider": provider,
            "label": label,
            "status": "error",
            "detail": message,
            "branch": source.get("branch"),
            "url": "",  # an error row has nothing to open, by design
            "finishedAt": None,
            "error": message,
        }
    )


def collect_source(source: dict, index: int, registry: dict, ctx: Context) -> dict:
    provider_name = source.get("provider", "")
    module = registry.get(provider_name)
    if module is None:
        available = ", ".join(canonical_names(registry))
        return error_row(
            source,
            index,
            f"unknown provider '{provider_name}' "
            f"(available: {available or 'none'})",
        )
    canonical = str(getattr(module, "PROVIDER", provider_name))
    try:
        result = module.fetch(source, ctx) or {}
    except ProviderFail as error:
        return error_row({**source, "provider": canonical}, index, str(error))
    except Exception as error:  # bug in a provider plugin
        return error_row(
            {**source, "provider": canonical},
            index,
            f"provider crashed: {type(error).__name__}: {error}",
        )

    # The key is capped before it is interpolated into the id and the label,
    # so a remote value cannot reach either through the fallback path.
    key = clean_text(result.get("key") or source.get("id") or index, MAX_ID_BYTES)
    return normalize_row(
        {
            "id": source.get("id") or f"{canonical}:{key}",
            "provider": canonical,
            "label": source.get("label") or result.get("label") or key,
            "status": result.get("status", "unknown"),
            "detail": result.get("detail"),
            "branch": result.get("branch") or source.get("branch"),
            "url": result.get("url"),
            "finishedAt": result.get("finished_at"),
            "error": None,
        }
    )


def collect(args) -> dict:
    config_path = (
        Path(args.config).expanduser() if args.config else default_config_path()
    )
    config, config_hint = load_config(config_path)
    registry, provider_errors = load_providers(args.providers_dir)
    sources = merged_sources(config)
    truncated = len(sources) > MAX_SOURCES
    sources = sources[:MAX_SOURCES]

    truncated_hint = (
        f"Only the first {MAX_SOURCES} [[sources]] are watched." if truncated else ""
    )
    no_sources_hint = (
        ""
        if sources
        else (
            f"{config_path.name} has no [[sources]] yet — list the "
            "pipelines you want to watch."
        )
    )
    provider_hint = provider_errors[0] if provider_errors else ""
    # configHint is one slot in the snapshot: first applicable candidate
    # wins, broadest problem first.
    hint = clean_text(
        config_hint or truncated_hint or no_sources_hint or provider_hint,
        MAX_HINT_BYTES,
    )

    cache = HttpCache(cache_dir() / "http-cache.json", enabled=not args.no_cache)
    rows_cache = RowCache(cache_dir() / "rows.json", enabled=not args.no_cache)
    ctx = Context(timeout=args.timeout, cache=cache)

    # A source with its own refresh_interval_sec is served from the row cache
    # until it comes due; everything else is fetched on every tick.
    now = int(time.time())
    # A provider that cannot be fetched cheaply (no ETags to revalidate)
    # declares its own DEFAULT_REFRESH_SEC; an explicit config value — on the
    # source or global — still wins, and an explicit 0 still means every tick.
    # The declared value is itself validated first: a provider module is as
    # allowed to be buggy as a config file, and an unclamped or non-numeric
    # default must degrade (to every-tick, or to the 1h cap), never crash the
    # snapshot or smuggle an interval past the 15s..1h clamp.
    intervals = [
        refresh_interval(
            source.get("refresh_interval_sec"),
            refresh_interval(
                getattr(
                    registry.get(source.get("provider", "")),
                    "DEFAULT_REFRESH_SEC",
                    None,
                )
            ),
        )
        for source in sources
    ]
    # Only a source with an interval can ever hit the row cache, so only
    # those pay for the serialize-and-hash key.
    keys = [
        RowCache.key(source) if interval > 0 else ""
        for source, interval in zip(sources, intervals)
    ]
    rows: list = [None] * len(sources)
    due: list[int] = []
    for index in range(len(sources)):
        cached = rows_cache.fresh_row(keys[index], intervals[index], now)
        if cached is None:
            due.append(index)
        else:
            # Re-normalized rather than trusted: an entry written by an older
            # collector predates the field caps.
            rows[index] = normalize_row(cached)

    if due:
        workers = max(1, min(8, len(due)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(collect_source, sources[index], index, registry, ctx): index
                for index in due
            }
            deadline = time.monotonic() + args.budget
            for future in futures:
                index = futures[future]
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    rows[index] = future.result(timeout=remaining)
                except concurrent.futures.TimeoutError:
                    future.cancel()
                    rows[index] = error_row(
                        sources[index], index, f"timed out after {args.budget:.0f}s"
                    )
                except Exception as error:
                    rows[index] = error_row(sources[index], index, str(error))
        for index in due:
            row = rows[index]
            if intervals[index] > 0 and row and row.get("status") != "error":
                rows_cache.put(keys[index], row, now)
    cache.save()
    rows_cache.save()

    return {
        "ok": True,
        "generatedAt": int(time.time()),
        "configPath": str(config_path),
        "configHint": hint,
        "providers": canonical_names(registry),
        "pollIntervalSec": min(intervals) if intervals else 0,
        "sources": rows,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config",
        default="",
        help="path to config.toml/.json (default: "
        "~/.config/everything-green/config.toml)",
    )
    parser.add_argument(
        "--timeout", type=float, default=8.0, help="per-request timeout in seconds"
    )
    parser.add_argument(
        "--budget", type=float, default=20.0, help="total time budget in seconds"
    )
    parser.add_argument(
        "--providers-dir",
        action="append",
        default=[],
        help="extra provider plugin directory (repeatable)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="skip the ETag and refresh-interval caches",
    )
    parser.add_argument(
        "--list-providers",
        action="store_true",
        help="print the loaded provider plugins and exit",
    )
    args = parser.parse_args(argv)

    if args.list_providers:
        registry, errors = load_providers(args.providers_dir)
        listing = {
            "providers": {
                name: {
                    "module": getattr(module, "__file__", "?"),
                    "canonical": str(getattr(module, "PROVIDER", name)),
                    "doc": (
                        (module.__doc__ or "").strip().splitlines()[0]
                        if module.__doc__
                        else ""
                    ),
                }
                for name, module in sorted(registry.items())
            },
            "errors": errors,
        }
        print(json.dumps(listing, indent=2))
        return 0

    try:
        # Serializing inside the guard is the point: a third-party provider can
        # return a value json cannot encode, and a TypeError raised while
        # printing would leave the widget with an empty stdout and no reason.
        payload = json.dumps(collect(args))
    except Exception as error:  # absolute last resort: still emit JSON
        payload = json.dumps(
            {
                "ok": False,
                "generatedAt": int(time.time()),
                "configPath": "",
                "configHint": clean_text(
                    f"collector crashed: {type(error).__name__}: {error}",
                    MAX_HINT_BYTES,
                ),
                "providers": [],
                "pollIntervalSec": 0,
                "sources": [],
            }
        )
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
