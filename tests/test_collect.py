"""Tests for the collector core: config handling, normalization, provider
plugin loading/overriding, and HTTP (ETag cache) against a local server."""

import argparse
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collect

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def make_ctx(timeout=5):
    """A Context whose cache is disabled — a disabled cache never touches its
    path, so no temp dir is needed. For tests of everything but the cache."""
    cache = collect.HttpCache(Path("unused-cache.json"), enabled=False)
    return collect.Context(timeout=timeout, cache=cache)


class TmpDirTest(unittest.TestCase):
    """Base for tests that need a scratch directory as ``self.tmp``."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tmp_path(self, name) -> Path:
        return Path(self.tmp.name) / name


class IsoToEpochTest(unittest.TestCase):
    def test_parses_common_shapes(self):
        self.assertEqual(collect.iso_to_epoch("1970-01-01T00:01:00Z"), 60)
        self.assertEqual(collect.iso_to_epoch("1970-01-01T01:01:00+01:00"), 60)
        self.assertEqual(collect.iso_to_epoch("1970-01-01T00:01:00.500Z"), 60)
        self.assertEqual(collect.iso_to_epoch("1970-01-01T00:01:00"), 60)

    def test_rejects_garbage(self):
        self.assertIsNone(collect.iso_to_epoch(None))
        self.assertIsNone(collect.iso_to_epoch(""))
        self.assertIsNone(collect.iso_to_epoch("not a date"))
        self.assertIsNone(collect.iso_to_epoch(12345))


class ConfigTest(TmpDirTest):
    def write(self, name, text):
        path = self.tmp_path(name)
        path.write_text(text)
        return path

    def test_missing_config_yields_hint(self):
        config, hint = collect.load_config(self.tmp_path("nope.toml"))
        self.assertEqual(config, {})
        self.assertIn("config.example.toml", hint)

    def test_broken_toml_yields_hint(self):
        path = self.write("config.toml", "[[sources]\nprovider=")
        config, hint = collect.load_config(path)
        self.assertEqual(config, {})
        self.assertIn("config.toml", hint)

    def test_json_config_is_accepted(self):
        path = self.write(
            "config.json", json.dumps({"sources": [{"provider": "jenkins"}]})
        )
        config, hint = collect.load_config(path)
        self.assertEqual(hint, "")
        self.assertEqual(config["sources"][0]["provider"], "jenkins")

    def test_provider_defaults_merge_under_sources(self):
        config = {
            "providers": {"github": {"token_env": "T", "branch": "dev"}},
            "sources": [
                {"provider": "github", "repo": "o/r", "branch": "main"},
                {"provider": "gitlab", "project": "g/p"},
                {"provider": "github", "repo": "o/x", "enabled": False},
            ],
        }
        sources = collect.merged_sources(config)
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[0]["token_env"], "T")
        self.assertEqual(sources[0]["branch"], "main")  # source wins
        self.assertNotIn("token_env", sources[1])


class RefreshIntervalTest(unittest.TestCase):
    def test_absent_or_zero_means_every_tick(self):
        self.assertEqual(collect.refresh_interval(None), 0)
        self.assertEqual(collect.refresh_interval(0), 0)
        self.assertEqual(collect.refresh_interval(-5), 0)

    def test_clamped_to_the_supported_range(self):
        self.assertEqual(collect.refresh_interval(5), 15)
        self.assertEqual(collect.refresh_interval(120), 120)
        self.assertEqual(collect.refresh_interval(99999), 3600)

    def test_garbage_falls_back_to_the_default(self):
        self.assertEqual(collect.refresh_interval("soon"), 0)
        self.assertEqual(collect.refresh_interval([60]), 0)
        self.assertEqual(collect.refresh_interval("90"), 90)  # TOML-ish string

    def test_precedence_source_over_provider_over_global(self):
        config = {
            "refresh_interval_sec": 60,
            "providers": {"github": {"refresh_interval_sec": 120}},
            "sources": [
                {"provider": "github", "repo": "o/a"},
                {"provider": "github", "repo": "o/b", "refresh_interval_sec": 300},
                {"provider": "gitlab", "project": "g/p"},
            ],
        }
        got = [s["refresh_interval_sec"] for s in collect.merged_sources(config)]
        self.assertEqual(got, [120, 300, 60])

    def test_no_global_leaves_sources_alone(self):
        config = {"sources": [{"provider": "github", "repo": "o/a"}]}
        self.assertNotIn("refresh_interval_sec", collect.merged_sources(config)[0])


class RowCacheTest(TmpDirTest):
    def setUp(self):
        super().setUp()
        self.path = self.tmp_path("rows.json")

    def test_serves_a_row_until_the_interval_elapses(self):
        cache = collect.RowCache(self.path)
        key = collect.RowCache.key({"provider": "fake", "repo": "o/r"})
        cache.put(key, {"status": "success"}, 1000)
        self.assertEqual(cache.fresh_row(key, 60, 1030), {"status": "success"})
        self.assertIsNone(cache.fresh_row(key, 60, 1060))

    def test_zero_interval_never_serves_from_cache(self):
        cache = collect.RowCache(self.path)
        key = collect.RowCache.key({"provider": "fake"})
        cache.put(key, {"status": "success"}, 1000)
        self.assertIsNone(cache.fresh_row(key, 0, 1000))

    def test_editing_the_source_invalidates_its_entry(self):
        first = collect.RowCache.key({"provider": "fake", "branch": "main"})
        second = collect.RowCache.key({"provider": "fake", "branch": "dev"})
        self.assertNotEqual(first, second)

    def test_survives_a_round_trip_but_not_disabled_mode(self):
        now = int(time.time())  # saving applies the TTL against the real clock
        cache = collect.RowCache(self.path)
        key = collect.RowCache.key({"provider": "fake"})
        cache.put(key, {"status": "success"}, now)
        cache.save()
        self.assertEqual(
            collect.RowCache(self.path).fresh_row(key, 60, now), {"status": "success"}
        )
        self.assertIsNone(
            collect.RowCache(self.path, enabled=False).fresh_row(key, 60, now)
        )

    def test_a_stale_entry_is_not_written_back(self):
        cache = collect.RowCache(self.path)
        key = collect.RowCache.key({"provider": "fake"})
        cache.put(
            key, {"status": "success"}, int(time.time()) - collect.CACHE_TTL_SEC - 60
        )
        cache.save()
        self.assertEqual(collect.RowCache(self.path).entries, {})


class HttpCacheTouchTest(TmpDirTest):
    """The TTL has to measure last *use*, not last full fetch: an entry that
    revalidates with a 304 every minute is alive, and dropping it once a day
    costs the full response the ETag cache exists to avoid."""

    def setUp(self):
        super().setUp()
        self.path = self.tmp_path("http-cache.json")

    def test_touch_refreshes_the_timestamp_and_dirties_the_cache(self):
        cache = collect.HttpCache(self.path)
        cache.entries["k"] = {"etag": "e", "body": "b", "ts": int(time.time()) - 3600}
        cache.dirty = False
        cache.touch("k")
        self.assertTrue(cache.dirty)
        self.assertGreater(cache.entries["k"]["ts"], int(time.time()) - 5)

    def test_touch_ignores_a_key_that_is_not_there(self):
        cache = collect.HttpCache(self.path)
        cache.touch("missing")
        self.assertFalse(cache.dirty)

    def test_a_recent_stamp_is_not_rewritten(self):
        """Steady-state ticks where every source 304s must stay write-free:
        re-stamping on every revalidation would rewrite the whole cache file
        each tick just to move timestamps."""
        cache = collect.HttpCache(self.path)
        cache.entries["k"] = {"etag": "e", "body": "b", "ts": int(time.time()) - 60}
        cache.dirty = False
        cache.touch("k")
        self.assertFalse(cache.dirty)


class FakeModule:
    PROVIDER = "fake"

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def fetch(self, source, ctx):
        if self.error:
            raise self.error
        return self.result


class CollectSourceTest(unittest.TestCase):
    def test_normalizes_a_good_result(self):
        module = FakeModule(
            {
                "status": "success",
                "key": "k",
                "label": "L",
                "detail": "d",
                "url": "https://x",
                "branch": "b",
                "finished_at": 12,
            }
        )
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(
            row,
            {
                "id": "fake:k",
                "provider": "fake",
                "label": "L",
                "status": "success",
                "detail": "d",
                "branch": "b",
                "url": "https://x",
                "finishedAt": 12,
                "error": None,
            },
        )

    def test_source_label_and_id_win(self):
        module = FakeModule({"status": "success", "key": "k", "label": "L"})
        row = collect.collect_source(
            {"provider": "fake", "label": "mine", "id": "custom"},
            0,
            {"fake": module},
            make_ctx(),
        )
        self.assertEqual(row["label"], "mine")
        self.assertEqual(row["id"], "custom")

    def test_unvocabulary_status_becomes_unknown(self):
        module = FakeModule({"status": "purple"})
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(row["status"], "unknown")

    def test_unknown_provider_is_an_error_row(self):
        row = collect.collect_source({"provider": "nope"}, 3, {}, make_ctx())
        self.assertEqual(row["status"], "error")
        self.assertIn("unknown provider 'nope'", row["error"])
        self.assertEqual(row["id"], "nope:3")

    def test_provider_fail_is_a_clean_error_row(self):
        module = FakeModule(error=collect.ProviderFail("bad token"))
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"], "bad token")

    def test_error_row_keeps_the_stable_source_identity(self):
        module = FakeModule(error=collect.ProviderFail("boom"))
        row = collect.collect_source(
            {"provider": "fake", "repo": "o/r", "branch": "main"},
            0,
            {"fake": module},
            make_ctx(),
        )
        self.assertEqual(row["id"], "fake:o/r@main")
        self.assertEqual(row["label"], "o/r@main")
        self.assertEqual(row["branch"], "main")

    def test_provider_crash_is_contained(self):
        module = FakeModule(error=KeyError("boom"))
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(row["status"], "error")
        self.assertIn("provider crashed", row["error"])
        self.assertIn("KeyError", row["error"])


class CleanTextTest(unittest.TestCase):
    """clean_text is the single owner of every string the snapshot carries."""

    def test_flattens_to_one_line(self):
        self.assertEqual(collect.clean_text("a\nb\tc", 100), "a b c")
        self.assertEqual(collect.clean_text("  padded  ", 100), "padded")
        self.assertEqual(collect.clean_text("a \r\n\n b", 100), "a b")

    def test_truncates_by_bytes_and_marks_it(self):
        out = collect.clean_text("x" * 1000, 20)
        self.assertEqual(len(out.encode()), 20)
        self.assertTrue(out.endswith("…"))

    def test_truncation_never_splits_a_character(self):
        # Every character is 4 bytes, so the cut lands mid-character.
        out = collect.clean_text("\U0001f600" * 50, 20)
        self.assertLessEqual(len(out.encode()), 20)
        self.assertEqual(out, "\U0001f600" * 4 + "…")

    def test_a_lone_surrogate_does_not_break_the_encode(self):
        # json.loads turns a "\\ud800" escape into a lone surrogate, which
        # strict UTF-8 refuses. The byte cap must measure such a string, not
        # raise on it — and json.dumps escapes it back out on the way to the
        # widget, so nothing downstream has to care either.
        surrogate = json.loads('"a\\ud800b"')
        self.assertEqual(collect.clean_text(surrogate, 100), surrogate)
        row = collect.normalize_row({"label": surrogate, "status": "failed"})
        payload = json.dumps({"configHint": "", "sources": [row]})
        self.assertEqual(json.loads(payload)["sources"][0]["label"], surrogate)

    def test_astral_characters_survive(self):
        self.assertEqual(collect.clean_text("a\U0001f600b", 100), "a\U0001f600b")

    def test_coerces_non_strings(self):
        self.assertEqual(collect.clean_text(7, 100), "7")
        # None is "", not "None": it means an absent field, and agreeing with
        # the Model.js twin is what lets both callers drop their `or ""`.
        self.assertEqual(collect.clean_text(None, 100), "")


class SafeUrlTest(unittest.TestCase):
    def test_accepts_http_and_https(self):
        for url in (
            "https://github.com/o/r/actions/runs/7",
            "http://jenkins.internal:8080/job/build/12/",
            "https://gitlab.example.com/g/p/-/pipelines?ref=main%2Ffix",
            "HTTPS://EXAMPLE.COM/x",
        ):
            self.assertEqual(collect.safe_url(url), url)

    def test_rejects_everything_else(self):
        for url in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,<script>1</script>",
            "//evil.example/x",
            "--app=https://evil.example",  # argv, not a scheme
            "-remote-tab",
            "ftp://example.com/x",
            "https://",
            "http:///no-host",
            "example.com/x",
            "",
            None,
        ):
            self.assertEqual(collect.safe_url(url), "", url)

    def test_a_url_that_needs_truncating_is_dropped_not_cut(self):
        # A cut URL is a different URL, so the length cap must reject rather
        # than shorten. clean_text appends "…", which fails the shape check.
        self.assertEqual(collect.safe_url("https://x/" + "a" * 5000), "")


class EpochSecondsTest(unittest.TestCase):
    def test_accepts_plausible_timestamps(self):
        self.assertEqual(collect.epoch_seconds(1755549000), 1755549000)
        self.assertEqual(collect.epoch_seconds(1755549000.9), 1755549000)

    def test_rejects_anything_else(self):
        for value in (
            None,
            "soon",
            True,
            0,
            -1,
            float("inf"),
            float("nan"),
            1e18,
            collect.MAX_EPOCH_SEC,
        ):
            self.assertIsNone(collect.epoch_seconds(value), value)


class RowHygieneTest(unittest.TestCase):
    """Every row is capped and flattened, whoever built it."""

    def hostile_row(self):
        module = FakeModule(
            {
                "status": "failed",
                "key": "k" * 500,
                "label": "L" * 500,
                "detail": "d" * 500 + "\nsecond line",
                "branch": "b" * 500,
                "url": "javascript:alert(1)",
                "finished_at": "not a number",
            }
        )
        return collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )

    def test_fields_are_capped(self):
        row = self.hostile_row()
        self.assertLessEqual(len(row["label"].encode()), collect.MAX_LABEL_BYTES)
        self.assertLessEqual(len(row["detail"].encode()), collect.MAX_DETAIL_BYTES)
        self.assertLessEqual(len(row["branch"].encode()), collect.MAX_BRANCH_BYTES)
        self.assertLessEqual(len(row["id"].encode()), collect.MAX_ID_BYTES)
        self.assertTrue(row["detail"].endswith("…"))
        # PlainText disables markup, not line breaks: a newline here would
        # still grow the row and push the panel around.
        self.assertNotIn("\n", row["detail"])

    def test_a_hostile_url_and_timestamp_are_dropped(self):
        row = self.hostile_row()
        self.assertEqual(row["url"], "")
        self.assertIsNone(row["finishedAt"])

    def test_error_rows_are_capped_too(self):
        module = FakeModule(error=collect.ProviderFail("e" * 900 + "\nmore"))
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertLessEqual(len(row["error"].encode()), collect.MAX_DETAIL_BYTES)
        self.assertEqual(row["detail"], row["error"])
        self.assertNotIn("\n", row["error"])

    def test_a_provider_cannot_add_keys(self):
        module = FakeModule({"status": "success", "key": "k", "extra": "sneaky"})
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(
            sorted(row),
            ["branch", "detail", "error", "finishedAt", "id", "label", "provider",
             "status", "url"],
        )

    def test_a_good_row_is_left_alone(self):
        module = FakeModule(
            {
                "status": "success",
                "key": "o/r@main",
                "label": "demo",
                "detail": "CI #7 · push",
                "branch": "main",
                "url": "https://github.com/o/r/actions/runs/7",
                "finished_at": 1755549000,
            }
        )
        row = collect.collect_source(
            {"provider": "fake"}, 0, {"fake": module}, make_ctx()
        )
        self.assertEqual(row["detail"], "CI #7 · push")
        self.assertEqual(row["url"], "https://github.com/o/r/actions/runs/7")
        self.assertEqual(row["finishedAt"], 1755549000)


class SnapshotSizeTest(unittest.TestCase):
    """MAX_SNAPSHOT_BYTES is derived from the field caps and nothing enforces
    it at runtime — normalize_row bounds the total by construction. This is
    what holds the derivation to that promise, so widening a field cap without
    widening the total fails here rather than in someone's session."""

    def test_the_fattest_possible_snapshot_fits_the_derived_total(self):
        row = collect.normalize_row(
            {
                "id": "i" * collect.MAX_ID_BYTES,
                "provider": "p" * collect.MAX_PROVIDER_BYTES,
                "label": "L" * collect.MAX_LABEL_BYTES,
                "status": "failed",
                "detail": "d" * collect.MAX_DETAIL_BYTES,
                "branch": "b" * collect.MAX_BRANCH_BYTES,
                "url": "https://x/" + "a" * (collect.MAX_URL_BYTES - 10),
                "finishedAt": 1755549000,
                "error": "e" * collect.MAX_DETAIL_BYTES,
            }
        )
        self.assertEqual(len(row["url"]), collect.MAX_URL_BYTES)  # not rejected
        snapshot = {
            "ok": True,
            "generatedAt": 0,
            "configPath": "p" * 4096,
            "configHint": "h" * collect.MAX_HINT_BYTES,
            "providers": ["provider"] * 20,
            "pollIntervalSec": 0,
            "sources": [dict(row) for _ in range(collect.MAX_SOURCES)],
        }
        self.assertLess(
            len(json.dumps(snapshot).encode()), collect.MAX_SNAPSHOT_BYTES
        )


class CliTokenTest(TmpDirTest):
    """Context.cli_token against stub executables on a private PATH."""

    def setUp(self):
        super().setUp()
        self.bin_dir = self.tmp_path("bin")
        self.bin_dir.mkdir()
        self.calls_log = self.tmp_path("calls")
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.bin_dir}{os.pathsep}{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)

    def stub(self, name, script):
        path = self.bin_dir / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)

    def test_reads_and_caches_the_token(self):
        self.stub("fakecli", f'echo run >> "{self.calls_log}"\necho tok-abc\n')
        ctx = make_ctx()
        self.assertEqual(ctx.cli_token(["fakecli", "auth", "token"]), "tok-abc")
        self.assertEqual(ctx.cli_token(["fakecli", "auth", "token"]), "tok-abc")
        self.assertEqual(len(self.calls_log.read_text().splitlines()), 1)

    def test_missing_binary_is_none(self):
        self.assertIsNone(make_ctx().cli_token(["not-installed-anywhere-xyz"]))

    def test_failing_binary_is_none(self):
        self.stub("failcli", "echo not logged in >&2\nexit 1\n")
        self.assertIsNone(make_ctx().cli_token(["failcli"]))

    def test_empty_output_is_none(self):
        self.stub("quietcli", "exit 0\n")
        self.assertIsNone(make_ctx().cli_token(["quietcli"]))

    def test_first_line_wins(self):
        self.stub("noisycli", "echo tok-1\necho warning: extra\n")
        self.assertEqual(make_ctx().cli_token(["noisycli"]), "tok-1")


class QuietHandler(http.server.BaseHTTPRequestHandler):
    """A request handler that stays out of the test output."""

    def log_message(self, *args):
        pass


class ServedTest(TmpDirTest):
    """Runs a local threaded HTTP server for the duration of the class;
    subclasses pick ``handler_class`` and talk to ``self.base``."""

    handler_class: type

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), cls.handler_class
        )
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()


class Handler(QuietHandler):
    """Serves a GitHub-ish payload with an ETag; counts requests and full
    (non-304) responses."""

    full_responses = 0
    requests = 0
    last_auth = None

    def do_GET(self):
        Handler.requests += 1
        Handler.last_auth = self.headers.get("Authorization")
        if self.path.startswith("/secret"):
            self.send_response(401)
            self.end_headers()
            return
        if self.headers.get("If-None-Match") == '"v1"':
            self.send_response(304)
            self.end_headers()
            return
        Handler.full_responses += 1
        body = json.dumps(
            {
                "workflow_runs": [
                    {
                        "status": "completed",
                        "conclusion": "success",
                        "name": "CI",
                        "run_number": 7,
                        "event": "push",
                        "head_branch": "main",
                        "html_url": "http://example.com/run/7",
                        "updated_at": "2026-08-18T12:00:00Z",
                    }
                ]
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", '"v1"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HttpAndEndToEndTest(ServedTest):
    handler_class = Handler

    def setUp(self):
        super().setUp()
        Handler.full_responses = 0
        Handler.requests = 0
        Handler.last_auth = None
        self.env = dict(
            os.environ,
            XDG_CONFIG_HOME=str(self.tmp_path("config")),
            XDG_RUNTIME_DIR=str(self.tmp_path("runtime")),
            no_proxy="127.0.0.1,localhost",
            NO_PROXY="127.0.0.1,localhost",
        )
        os.makedirs(self.env["XDG_RUNTIME_DIR"])

    def run_collector(self, config_text, *args):
        """Run the collector as the widget does and return its raw stdout."""
        config_path = self.tmp_path("config.toml")
        config_path.write_text(config_text)
        run = subprocess.run(
            [
                sys.executable,
                str(PLUGIN_DIR / "collect.py"),
                "--config",
                str(config_path),
                *args,
            ],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def collect_snapshot(self, config_text, *args):
        return json.loads(self.run_collector(config_text, *args))

    def test_etag_cache_avoids_refetching_bodies(self):
        cache = collect.HttpCache(self.tmp_path("http.json"))
        ctx = collect.Context(timeout=5, cache=cache)
        old_env = {k: os.environ.get(k) for k in ("no_proxy", "NO_PROXY")}
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        try:
            first = ctx.get_json(self.base + "/repos/o/r/actions/runs")
            cache.save()
            cache2 = collect.HttpCache(self.tmp_path("http.json"))
            second = collect.Context(timeout=5, cache=cache2).get_json(
                self.base + "/repos/o/r/actions/runs"
            )
        finally:
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(first, second)
        self.assertEqual(Handler.full_responses, 1)

    def test_http_401_is_a_clean_failure(self):
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        with self.assertRaises(collect.ProviderFail) as caught:
            make_ctx().get_json(self.base + "/secret")
        self.assertIn("authentication failed", str(caught.exception))

    def test_end_to_end_github_source(self):
        snapshot = self.collect_snapshot(f"""
[[sources]]
provider = "github"
repo = "o/r"
branch = "main"
base_url = "{self.base}"
label = "demo"
""")
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["configHint"], "")
        self.assertIn("github", snapshot["providers"])
        row = snapshot["sources"][0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["label"], "demo")
        self.assertEqual(row["provider"], "github")
        self.assertEqual(row["id"], "github:o/r@main")
        self.assertEqual(row["detail"], "CI #7 · push")

    def test_interval_serves_the_cached_row_until_it_is_due(self):
        config = f"""
refresh_interval_sec = 3600

[[sources]]
provider = "github"
repo = "o/r"
branch = "main"
base_url = "{self.base}"
"""
        first = self.collect_snapshot(config)
        self.assertEqual(Handler.requests, 1)
        self.assertEqual(first["pollIntervalSec"], 3600)

        second = self.collect_snapshot(config)
        self.assertEqual(Handler.requests, 1)  # not due: no request at all
        self.assertEqual(second["sources"], first["sources"])

        self.collect_snapshot(config, "--no-cache")
        self.assertEqual(Handler.requests, 2)

    def test_without_an_interval_every_tick_fetches(self):
        config = f"""
[[sources]]
provider = "github"
repo = "o/r"
base_url = "{self.base}"
"""
        snapshot = self.collect_snapshot(config)
        self.assertEqual(snapshot["pollIntervalSec"], 0)
        self.collect_snapshot(config)
        self.assertEqual(Handler.requests, 2)

    def test_errors_are_never_held_back_by_the_interval(self):
        config = """
refresh_interval_sec = 3600

[[sources]]
provider = "github"
repo = "o/r"
base_url = "http://127.0.0.1:1"
auth = "none"
"""
        first = self.collect_snapshot(config, "--timeout", "2")
        self.assertEqual(first["sources"][0]["status"], "error")
        second = self.collect_snapshot(config, "--timeout", "2")
        self.assertEqual(second["sources"][0]["status"], "error")
        self.assertGreater(second["generatedAt"], 0)

    def test_poll_interval_is_the_shortest_source_interval(self):
        snapshot = self.collect_snapshot(f"""
refresh_interval_sec = 600

[[sources]]
provider = "github"
repo = "o/r"
base_url = "{self.base}"

[[sources]]
provider = "github"
repo = "o/fast"
base_url = "{self.base}"
refresh_interval_sec = 30
""")
        self.assertEqual(snapshot["pollIntervalSec"], 30)

    def test_end_to_end_gh_cli_token_fallback(self):
        bin_dir = self.tmp_path("bin")
        bin_dir.mkdir()
        stub = bin_dir / "gh"
        stub.write_text("#!/bin/sh\necho stub-tok\n")
        stub.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        for name in ("GITHUB_TOKEN", "GH_TOKEN"):
            self.env.pop(name, None)
        snapshot = self.collect_snapshot(f"""
[[sources]]
provider = "github"
repo = "o/r"
base_url = "{self.base}"
""")
        self.assertEqual(snapshot["sources"][0]["status"], "success")
        self.assertEqual(Handler.last_auth, "Bearer stub-tok")

    def test_unknown_provider_and_empty_config_hints(self):
        snapshot = self.collect_snapshot('[[sources]]\nprovider = "who-dis"\n')
        row = snapshot["sources"][0]
        self.assertEqual(row["status"], "error")
        self.assertIn("unknown provider", row["error"])
        self.assertIn("github", row["error"])

        empty = self.collect_snapshot("# nothing here\n")
        self.assertIn("[[sources]]", empty["configHint"])

    def test_source_count_is_capped(self):
        snapshot = self.collect_snapshot(
            self.sources_config("nope", collect.MAX_SOURCES + 5)
        )
        self.assertEqual(len(snapshot["sources"]), collect.MAX_SOURCES)
        self.assertIn(str(collect.MAX_SOURCES), snapshot["configHint"])

    def test_user_provider_dir_overrides_bundled(self):
        override_dir = (
            Path(self.env["XDG_CONFIG_HOME"]) / "everything-green" / "providers"
        )
        override_dir.mkdir(parents=True)
        (override_dir / "github.py").write_text(
            'PROVIDER = "github"\n'
            "def fetch(source, ctx):\n"
            '    return {"status": "warning", "key": "override",\n'
            '            "detail": "from user provider"}\n'
        )
        snapshot = self.collect_snapshot(
            '[[sources]]\nprovider = "github"\nrepo = "o/r"\n'
        )
        row = snapshot["sources"][0]
        self.assertEqual(row["status"], "warning")
        self.assertEqual(row["detail"], "from user provider")
        self.assertEqual(row["id"], "github:override")

    def test_third_party_provider_via_flag(self):
        extra_dir = self.provider_dir(
            "my-thing", '    return {"status": "success", "key": source["widget"]}\n'
        )
        snapshot = self.collect_snapshot(
            '[[sources]]\nprovider = "my-thing"\nwidget = "w1"\n',
            "--providers-dir",
            str(extra_dir),
        )
        row = snapshot["sources"][0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["id"], "my-thing:w1")
        self.assertIn("my-thing", snapshot["providers"])

    def provider_dir(self, name: str, body: str) -> Path:
        """A --providers-dir holding one provider module with ``body`` as its
        fetch(). Returns the directory to pass on the command line."""
        extra = self.tmp_path(f"providers-{name}")
        extra.mkdir(exist_ok=True)
        (extra / f"{name}.py").write_text(
            f'PROVIDER = "{name}"\ndef fetch(source, ctx):\n' + body
        )
        return extra

    @staticmethod
    def sources_config(provider: str, count: int) -> str:
        return "".join(
            f'[[sources]]\nprovider = "{provider}"\nrepo = "o/r{i}"\n'
            for i in range(count)
        )

    def test_a_hostile_provider_cannot_grow_the_snapshot(self):
        # MAX_RESPONSE_BYTES bounds one fetch; nothing used to bound what 200
        # of them become in a shell that holds the result for the session.
        extra = self.provider_dir(
            "hostile",
            '    return {"status": "failed", "key": "x" * 20000,\n'
            '            "label": "L" * 20000, "detail": "d" * 20000,\n'
            '            "branch": "b" * 20000, "url": "u" * 20000}\n'
        )
        stdout = self.run_collector(
            self.sources_config("hostile", collect.MAX_SOURCES),
            "--providers-dir",
            str(extra),
        )
        self.assertLessEqual(len(stdout.encode()), collect.MAX_SNAPSHOT_BYTES)
        snapshot = json.loads(stdout)
        self.assertEqual(len(snapshot["sources"]), collect.MAX_SOURCES)
        for row in snapshot["sources"]:
            self.assertLessEqual(len(row["label"].encode()), collect.MAX_LABEL_BYTES)
            self.assertLessEqual(len(row["detail"].encode()), collect.MAX_DETAIL_BYTES)
            self.assertEqual(row["url"], "")  # "uuuu…" has no scheme

    def test_an_unserializable_provider_value_still_emits_a_snapshot(self):
        # json.dumps used to run outside the last-resort guard, so this left
        # the widget with an empty stdout and no reason for it.
        extra = self.provider_dir(
            "hostile",
            '    return {"status": "success", "key": "k",\n'
            '            "finished_at": object()}\n'
        )
        snapshot = self.collect_snapshot(
            '[[sources]]\nprovider = "hostile"\n',
            "--providers-dir",
            str(extra),
        )
        self.assertIsNone(snapshot["sources"][0]["finishedAt"])

    def test_a_cached_row_from_an_older_collector_is_renormalized(self):
        # Row cache entries are bounded only by MAX_CACHED_BODY_BYTES, so an
        # entry written before the field caps existed is served fat.
        config = (
            '[[sources]]\nprovider = "github"\nrepo = "o/r"\n'
            "refresh_interval_sec = 300\n"
            f'base_url = "{self.base}"\n'
        )
        config_path = self.tmp_path("config.toml")
        config_path.write_text(config)
        source = collect.merged_sources(collect.load_config(config_path)[0])[0]
        cache_path = Path(self.env["XDG_RUNTIME_DIR"]) / "everything-green" / "rows.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    collect.RowCache.key(source): {
                        "ts": int(time.time()),
                        "row": {
                            "id": "github:o/r",
                            "provider": "github",
                            "label": "stale\nlabel",
                            "status": "success",
                            "detail": "d" * 5000,
                            "branch": "main",
                            "url": "javascript:alert(1)",
                            "finishedAt": "whenever",
                            "error": None,
                        },
                    }
                }
            )
        )
        snapshot = self.collect_snapshot(config)
        row = snapshot["sources"][0]
        self.assertEqual(row["label"], "stale label")
        self.assertLessEqual(len(row["detail"].encode()), collect.MAX_DETAIL_BYTES)
        self.assertEqual(row["url"], "")
        self.assertIsNone(row["finishedAt"])

    def test_broken_config_still_emits_snapshot(self):
        snapshot = self.collect_snapshot("[[sources]\nbroken")
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["sources"], [])
        self.assertIn("config.toml", snapshot["configHint"])


class HostileHandler(QuietHandler):
    """Answers the way a hostile or broken server would."""

    def start(self, length=None):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()  # no Content-Length: HTTP/1.0 closes to end it

    def do_GET(self):
        if self.path == "/flood":  # big but honest and within cap
            body = b'{"pad": "' + b"x" * 200_000 + b'"}'
            self.start(len(body))
            self.wfile.write(body)
        elif self.path == "/nolength":  # nothing declared, just too much
            self.start()
            self.wfile.write(b'{"pad": "' + b"x" * 400_000 + b'"}')
        else:  # one space every 250ms
            self.start()
            for _ in range(40):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.25)


class ResponseLimitTest(ServedTest):
    """A timeout bounds silence, not volume. These bound volume."""

    handler_class = HostileHandler

    def test_oversize_is_caught_while_reading(self):
        """A declared Content-Length cannot be trusted and a chunked response
        has none, so the streaming cap is what enforces the ceiling."""
        with self.assertRaises(collect.ProviderFail) as caught:
            make_ctx().get_json(self.base + "/nolength")
        self.assertIn("larger than", str(caught.exception))

    def test_a_body_under_the_cap_still_works(self):
        self.assertEqual(len(make_ctx().get_json(self.base + "/flood")["pad"]), 200_000)

    def test_slow_drip_hits_the_total_deadline(self):
        started = time.monotonic()
        with self.assertRaises(collect.ProviderFail):
            make_ctx(timeout=1).get_json(self.base + "/drip")
        # 40 × 250ms of drip is 10s of stream; the deadline stops it near 1s.
        self.assertLess(time.monotonic() - started, 6)


class RunCappedTest(TmpDirTest):
    """token_cmd and cli_token run commands from the user's config. Bound
    what they can print and how long they can take."""

    def test_output_is_capped(self):
        code, out = collect.run_capped(["echo", "hello"], 5, 64)
        self.assertEqual((code, out.strip()), (0, "hello"))
        with self.assertRaises(subprocess.SubprocessError):
            collect.run_capped(["yes", "flood"], 5, 4096)

    def test_deadline_kills_the_child(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            collect.run_capped(["sleep", "30"], 0.5, 4096)
        self.assertLess(time.monotonic() - started, 10)

    def test_token_cmd_flood_fails_cleanly(self):
        with self.assertRaises(collect.ProviderFail):
            make_ctx().token({"token_cmd": "yes flood"})

    def test_cli_token_never_raises_on_a_flood(self):
        self.assertIsNone(make_ctx().cli_token(["yes", "flood"]))

    def test_token_file_must_be_small_enough_to_be_a_token(self):
        path = self.tmp_path("big.token")
        path.write_text("x" * (collect.MAX_SECRET_BYTES + 10))
        with self.assertRaises(collect.ProviderFail):
            make_ctx().token({"token_file": str(path)})
        path.write_text("  real-token\n")
        self.assertEqual(make_ctx().token({"token_file": str(path)}), "real-token")


class CardinalityAndFileSizeTest(TmpDirTest):
    def test_oversized_config_is_not_parsed(self):
        path = self.tmp_path("config.toml")
        path.write_text("# pad\n" * (collect.MAX_CONFIG_BYTES // 6 + 100))
        config, hint = collect.load_config(path)
        self.assertEqual(config, {})
        self.assertIn("refusing to parse", hint)

    def test_oversized_cache_file_is_ignored(self):
        path = self.tmp_path("cache.json")
        path.write_text(json.dumps({"k": {"ts": int(time.time()), "body": "x" * 100}}))
        self.assertNotEqual(collect.read_json_cache(path), {})
        with mock.patch.object(collect, "MAX_CACHE_FILE_BYTES", 8):
            self.assertEqual(collect.read_json_cache(path), {})

    def write_cache(self, name, count, age=lambda i: 0):
        """A cache file of ``count`` entries, entry i stamped ``age(i)``
        seconds ago — so the newest entry has the highest index."""
        path = self.tmp_path(name)
        now = int(time.time())
        path.write_text(
            json.dumps(
                {
                    str(i): {"etag": "e", "body": "b", "ts": now - age(i)}
                    for i in range(count)
                }
            )
        )
        return path

    def test_entries_are_trimmed_on_load_not_only_on_save(self):
        over = collect.MAX_CACHE_ENTRIES + 40
        path = self.write_cache("http-cache.json", over, age=lambda i: over - i)
        cache = collect.HttpCache(path)
        self.assertEqual(len(cache.entries), collect.MAX_CACHE_ENTRIES)
        self.assertIn(str(over - 1), cache.entries)  # newest kept
        self.assertNotIn("0", cache.entries)  # oldest dropped

    def test_expired_entries_are_dropped_on_load(self):
        path = self.write_cache(
            "http-cache.json", 4, age=lambda i: 0 if i else collect.CACHE_TTL_SEC + 60
        )
        self.assertEqual(sorted(collect.HttpCache(path).entries), ["1", "2", "3"])


class PostHandler(QuietHandler):
    """Echoes the posted body back, with an ETag it should never get to use."""

    last_headers = None
    last_body = None
    status = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        PostHandler.last_body = self.rfile.read(length)
        PostHandler.last_headers = dict(self.headers)
        if PostHandler.status != 200:
            self.send_response(PostHandler.status)
            self.end_headers()
            return
        body = json.dumps({"echo": json.loads(PostHandler.last_body or b"{}")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", '"post-v1"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PostJsonTest(ServedTest):
    """Context.post_json: everything get_json guarantees, minus the cache."""

    handler_class = PostHandler

    def setUp(self):
        super().setUp()
        PostHandler.last_headers = None
        PostHandler.last_body = None
        PostHandler.status = 200
        self.cache_path = self.tmp_path("http-cache.json")
        self.cache = collect.HttpCache(self.cache_path, enabled=True)
        self.ctx = collect.Context(timeout=5, cache=self.cache)

    def post(self, payload, **kwargs):
        return self.ctx.post_json(f"{self.base}/graphql", payload, **kwargs)

    def test_round_trips_the_payload(self):
        sent = {"query": "{ viewer { login } }", "variables": {"q": "is:pr", "n": 5}}
        self.assertEqual(self.post(sent), {"echo": sent})
        self.assertEqual(json.loads(PostHandler.last_body), sent)

    def test_sets_json_content_type_and_the_shared_defaults(self):
        self.post({"a": 1}, headers={"Authorization": "Bearer t"})
        self.assertEqual(PostHandler.last_headers["Content-Type"], "application/json")
        self.assertEqual(PostHandler.last_headers["User-Agent"], collect.USER_AGENT)
        self.assertEqual(PostHandler.last_headers["Authorization"], "Bearer t")

    def test_an_explicit_content_type_wins(self):
        self.post({"a": 1}, headers={"Content-Type": "application/graphql+json"})
        self.assertEqual(
            PostHandler.last_headers["Content-Type"], "application/graphql+json"
        )

    def test_nothing_is_cached_even_though_the_server_sends_an_etag(self):
        """The cache key is url+auth, which cannot tell two POSTs to one
        endpoint apart — so a POST must stay out of the cache entirely, not
        merely miss it."""
        self.post({"n": 1})
        self.post({"n": 2})
        self.cache.save()
        self.assertEqual(self.cache.entries, {})
        self.assertFalse(self.cache_path.exists())
        self.assertNotIn("If-None-Match", PostHandler.last_headers)

    def test_http_errors_get_the_shared_token_free_message(self):
        """Also the pin that post_json routes through the same _send tail as
        get_json — the caps and network-error mapping ride along with it."""
        PostHandler.status = 401
        with self.assertRaises(collect.ProviderFail) as caught:
            self.post({"a": 1}, headers={"Authorization": "Bearer supersecret"})
        message = str(caught.exception)
        self.assertIn("authentication failed", message)
        self.assertNotIn("supersecret", message)

    def test_an_unserializable_payload_fails_cleanly(self):
        with self.assertRaises(collect.ProviderFail) as caught:
            self.post({"bad": object()})
        self.assertIn("could not encode", str(caught.exception))


class ProviderRefreshDefaultTest(TmpDirTest):
    """A provider that cannot revalidate cheaply declares DEFAULT_REFRESH_SEC;
    the collector honours it unless the config speaks."""

    def collect_with(self, config):
        config_path = self.tmp_path("config.toml")
        config_path.write_text(config)
        args = argparse.Namespace(
            config=str(config_path),
            timeout=1.0,
            budget=2.0,
            providers_dir=[],
            no_cache=False,
        )
        with unittest.mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.tmp_path("runtime"))}
        ):
            os.makedirs(self.tmp_path("runtime"), exist_ok=True)
            return collect.collect(args)

    def test_github_prs_declares_a_floor(self):
        registry, errors = collect.load_providers([])
        self.assertFalse(errors)
        self.assertEqual(registry["github-prs"].DEFAULT_REFRESH_SEC, 300)

    def test_default_applies_and_config_wins(self):
        source = {"provider": "github-prs", "user": "jf"}
        registry, _ = collect.load_providers([])

        def interval(overrides):
            merged = {**source, **overrides}
            return collect.refresh_interval(
                merged.get("refresh_interval_sec"),
                getattr(
                    registry.get(merged["provider"]), "DEFAULT_REFRESH_SEC", 0
                ),
            )

        self.assertEqual(interval({}), 300)
        self.assertEqual(interval({"refresh_interval_sec": 60}), 60)
        self.assertEqual(interval({"refresh_interval_sec": 0}), 0)

    def test_a_broken_provider_default_degrades_instead_of_crashing(self):
        """A provider module is as allowed to be buggy as a config file: a
        non-numeric DEFAULT_REFRESH_SEC must fall back to every-tick and an
        oversized one must hit the 1h clamp — the snapshot stays ok: true
        either way, and nothing sneaks past the interval bounds."""
        providers = self.tmp_path("providers")
        os.makedirs(providers)
        (providers / "typo_default.py").write_text(
            'PROVIDER = "typo-default"\n'
            'DEFAULT_REFRESH_SEC = "three hundred"\n'
            "def fetch(source, ctx):\n"
            '    return {"status": "success", "key": "x"}\n'
        )
        (providers / "huge_default.py").write_text(
            'PROVIDER = "huge-default"\n'
            "DEFAULT_REFRESH_SEC = 10**18\n"
            "def fetch(source, ctx):\n"
            '    return {"status": "success", "key": "x"}\n'
        )
        config_path = self.tmp_path("config.toml")
        config_path.write_text(
            '[[sources]]\nprovider = "typo-default"\n'
            '[[sources]]\nprovider = "huge-default"\n'
        )
        args = argparse.Namespace(
            config=str(config_path),
            timeout=1.0,
            budget=2.0,
            providers_dir=[str(providers)],
            no_cache=False,
        )
        with unittest.mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.tmp_path("runtime"))}
        ):
            os.makedirs(self.tmp_path("runtime"), exist_ok=True)
            snapshot = collect.collect(args)
        self.assertTrue(snapshot["ok"])
        # min() of the two resolved defaults: the typo fell back to 0.
        self.assertEqual(snapshot["pollIntervalSec"], 0)
        # And the huge one was clamped, not passed through: alone, it polls
        # at the 1h cap rather than in the year 10^10.
        config_path.write_text('[[sources]]\nprovider = "huge-default"\n')
        with unittest.mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.tmp_path("runtime"))}
        ):
            snapshot = collect.collect(args)
        self.assertEqual(snapshot["pollIntervalSec"], collect.MAX_REFRESH_SEC)

    def test_snapshot_poll_interval_reflects_the_provider_default(self):
        """End to end through collect(): an unconfigured github-prs source is
        row-cache eligible, so pollIntervalSec picks up the 300s floor (the
        fetch itself errors — no token — and error rows are never cached,
        but the interval is decided before the fetch)."""
        snapshot = self.collect_with(
            '[[sources]]\nprovider = "github-prs"\nuser = "jf"\n'
            'token = "t"\nbase_url = "http://127.0.0.1:1"\n'
        )
        self.assertEqual(snapshot["pollIntervalSec"], 300)


if __name__ == "__main__":
    unittest.main()
