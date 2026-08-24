"""Unit tests for the bundled provider plugins — no network involved."""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collect

# Epoch of the "2026-08-18T12:00:00Z" used in the payloads below, computed
# independently of the iso_to_epoch under test.
NOON = int(datetime(2026, 8, 18, 12, 0, tzinfo=timezone.utc).timestamp())


def load_bundled_providers():
    registry, errors = collect.load_providers([])
    assert not errors, errors
    return registry


REGISTRY = load_bundled_providers()


class FakeCtx:
    """Stands in for collect.Context: canned JSON instead of HTTP."""

    Fail = collect.ProviderFail
    quote = staticmethod(collect.Context.quote)
    iso_to_epoch = staticmethod(collect.iso_to_epoch)
    basic_auth = staticmethod(collect.Context.basic_auth)
    timeout = 5.0

    def __init__(self, payload=None, cli_tokens=None):
        self.payload = payload
        self.requests = []
        self.cli_calls = []
        self.cli_tokens = dict(cli_tokens or {})

    def get_json(self, url, headers=None, insecure=False):
        self.requests.append(
            {"url": url, "headers": dict(headers or {}), "insecure": insecure}
        )
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    def token(self, source, *env_names):
        return source.get("token")

    def cli_token(self, argv):
        self.cli_calls.append([str(part) for part in argv])
        return self.cli_tokens.get(str(argv[0]))


class GithubActionsTest(unittest.TestCase):
    provider = REGISTRY["github"]

    @staticmethod
    def run_payload(**overrides):
        run = {
            "status": "completed",
            "conclusion": "success",
            "name": "CI",
            "run_number": 142,
            "event": "push",
            "head_branch": "main",
            "html_url": "https://github.com/o/r/actions/runs/1",
            "updated_at": "2026-08-18T12:00:00Z",
        }
        run.update(overrides)
        return {"workflow_runs": [run]}

    def test_registered_under_aliases(self):
        self.assertIs(REGISTRY["github-actions"], self.provider)  # legacy name
        self.assertIs(REGISTRY["gha"], self.provider)

    def test_success_run(self):
        ctx = FakeCtx(self.run_payload())
        row = self.provider.fetch({"repo": "o/r", "branch": "main"}, ctx)
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["key"], "o/r@main")
        self.assertEqual(row["label"], "o/r")
        self.assertEqual(row["detail"], "CI #142 · push")
        self.assertEqual(row["branch"], "main")
        self.assertEqual(row["url"], "https://github.com/o/r/actions/runs/1")
        self.assertEqual(row["finished_at"], NOON)
        self.assertIn("branch=main", ctx.requests[0]["url"])
        self.assertIn("/repos/o/r/actions/runs", ctx.requests[0]["url"])

    def test_branch_is_the_configured_one_only(self):
        """The panel shows the branch the config asked for. Every run carries
        a head_branch, so falling back to it would print a branch for a
        source that watches all of them."""
        ctx = FakeCtx(self.run_payload(head_branch="some-topic"))
        self.assertEqual(self.provider.fetch({"repo": "o/r"}, ctx)["branch"], "")

    def test_status_and_conclusion_mapping(self):
        cases = [
            ({"status": "in_progress", "conclusion": None}, "running"),
            ({"status": "queued", "conclusion": None}, "pending"),
            ({"conclusion": "failure"}, "failed"),
            ({"conclusion": "timed_out"}, "failed"),
            ({"conclusion": "cancelled"}, "canceled"),
            ({"conclusion": "action_required"}, "warning"),
            ({"conclusion": "skipped"}, "unknown"),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                row = self.provider.fetch(
                    {"repo": "o/r"}, FakeCtx(self.run_payload(**overrides))
                )
                self.assertEqual(row["status"], expected)

    def test_no_runs_yet(self):
        row = self.provider.fetch({"repo": "o/r"}, FakeCtx({"workflow_runs": []}))
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["detail"], "no runs yet")
        self.assertEqual(row["url"], "https://github.com/o/r/actions")

    def test_a_workflow_costs_exactly_one_request(self):
        """Whatever is configured goes to the API verbatim. Nothing is looked
        up first, so watching a workflow never doubles a tick's requests."""
        for workflow in ["ci.yml", "release.yaml", "4242"]:
            with self.subTest(workflow=workflow):
                ctx = FakeCtx(self.run_payload())
                row = self.provider.fetch(
                    {"repo": "o/r", "workflow": workflow, "branch": "main"}, ctx
                )
                self.assertEqual(len(ctx.requests), 1)
                self.assertIn(
                    f"/actions/workflows/{workflow}/runs", ctx.requests[0]["url"]
                )
                self.assertIn("branch=main", ctx.requests[0]["url"])
                self.assertEqual(row["key"], f"o/r@main#{workflow}")

    def test_a_workflow_name_is_not_resolved(self):
        """A display name is sent as-is and 404s, rather than costing a
        lookup call on every tick to translate it."""
        ctx = FakeCtx(self.run_payload())
        self.provider.fetch({"repo": "o/r", "workflow": "CodeQL"}, ctx)
        self.assertEqual(len(ctx.requests), 1)
        self.assertIn("/actions/workflows/CodeQL/runs", ctx.requests[0]["url"])

    def test_token_becomes_bearer_header(self):
        ctx = FakeCtx(self.run_payload())
        self.provider.fetch({"repo": "o/r", "token": "sekret"}, ctx)
        self.assertEqual(ctx.requests[0]["headers"]["Authorization"], "Bearer sekret")

    def test_missing_repo_fails_cleanly(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({}, FakeCtx())
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({"repo": "no-slash"}, FakeCtx())

    def test_gh_cli_token_fallback(self):
        ctx = FakeCtx(self.run_payload(), cli_tokens={"gh": "cli-tok"})
        self.provider.fetch({"repo": "o/r"}, ctx)
        self.assertEqual(ctx.requests[0]["headers"]["Authorization"], "Bearer cli-tok")
        self.assertEqual(
            ctx.cli_calls, [["gh", "auth", "token", "--hostname", "github.com"]]
        )

    def test_gh_cli_fallback_uses_enterprise_hostname(self):
        ctx = FakeCtx(self.run_payload(), cli_tokens={"gh": "cli-tok"})
        self.provider.fetch(
            {"repo": "o/r", "base_url": "https://ghe.example.com/api/v3"}, ctx
        )
        self.assertEqual(ctx.cli_calls[0][-1], "ghe.example.com")

    def test_explicit_token_skips_the_cli(self):
        ctx = FakeCtx(self.run_payload(), cli_tokens={"gh": "cli-tok"})
        self.provider.fetch({"repo": "o/r", "token": "mine"}, ctx)
        self.assertEqual(ctx.requests[0]["headers"]["Authorization"], "Bearer mine")
        self.assertEqual(ctx.cli_calls, [])

    def test_auth_none_stays_anonymous(self):
        ctx = FakeCtx(self.run_payload(), cli_tokens={"gh": "cli-tok"})
        self.provider.fetch({"repo": "o/r", "auth": "none"}, ctx)
        self.assertNotIn("Authorization", ctx.requests[0]["headers"])
        self.assertEqual(ctx.cli_calls, [])


class GitlabCiTest(unittest.TestCase):
    provider = REGISTRY["gitlab"]

    def test_registered_under_aliases(self):
        self.assertIs(REGISTRY["gitlab-ci"], self.provider)  # legacy name

    @staticmethod
    def pipeline_payload(**overrides):
        pipeline = {
            "id": 987,
            "status": "success",
            "ref": "main",
            "source": "push",
            "web_url": "https://gitlab.com/g/p/-/pipelines/987",
            "updated_at": "2026-08-18T12:00:00.000Z",
        }
        pipeline.update(overrides)
        return [pipeline]

    def test_success_pipeline(self):
        ctx = FakeCtx(self.pipeline_payload())
        row = self.provider.fetch({"project": "g/p", "branch": "main"}, ctx)
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["key"], "g/p@main")
        self.assertEqual(row["detail"], "#987 · push")
        self.assertEqual(row["finished_at"], NOON)
        self.assertIn("/projects/g%2Fp/pipelines", ctx.requests[0]["url"])
        self.assertIn("ref=main", ctx.requests[0]["url"])

    def test_branch_is_the_configured_one_only(self):
        ctx = FakeCtx(self.pipeline_payload(ref="some-topic"))
        self.assertEqual(self.provider.fetch({"project": "g/p"}, ctx)["branch"], "")

    def test_status_mapping(self):
        cases = [
            ("failed", "failed"),
            ("canceled", "canceled"),
            ("manual", "warning"),
            ("running", "running"),
            ("created", "pending"),
            ("waiting_for_resource", "pending"),
            ("skipped", "unknown"),
        ]
        for gitlab_status, expected in cases:
            with self.subTest(status=gitlab_status):
                row = self.provider.fetch(
                    {"project": "g/p"},
                    FakeCtx(self.pipeline_payload(status=gitlab_status)),
                )
                self.assertEqual(row["status"], expected)

    def test_token_header(self):
        ctx = FakeCtx(self.pipeline_payload())
        self.provider.fetch({"project": "g/p", "token": "sekret"}, ctx)
        self.assertEqual(ctx.requests[0]["headers"]["PRIVATE-TOKEN"], "sekret")

    def test_no_pipelines_yet(self):
        row = self.provider.fetch({"project": "g/p"}, FakeCtx([]))
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["url"], "https://gitlab.com/g/p/-/pipelines")

    def test_non_list_response_fails(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({"project": "g/p"}, FakeCtx({"message": "404"}))

    def test_missing_project_fails(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({}, FakeCtx())

    def test_glab_cli_token_fallback(self):
        ctx = FakeCtx(self.pipeline_payload(), cli_tokens={"glab": "cli-tok"})
        self.provider.fetch({"project": "g/p"}, ctx)
        self.assertEqual(ctx.requests[0]["headers"]["PRIVATE-TOKEN"], "cli-tok")
        self.assertEqual(
            ctx.cli_calls, [["glab", "config", "get", "token", "-h", "gitlab.com"]]
        )

    def test_glab_cli_fallback_uses_instance_hostname(self):
        ctx = FakeCtx(self.pipeline_payload(), cli_tokens={"glab": "cli-tok"})
        self.provider.fetch(
            {"project": "g/p", "base_url": "https://git.example.com"}, ctx
        )
        self.assertEqual(ctx.cli_calls[0][-1], "git.example.com")

    def test_auth_none_stays_anonymous(self):
        ctx = FakeCtx(self.pipeline_payload(), cli_tokens={"glab": "cli-tok"})
        self.provider.fetch({"project": "g/p", "auth": "none"}, ctx)
        self.assertNotIn("PRIVATE-TOKEN", ctx.requests[0]["headers"])
        self.assertEqual(ctx.cli_calls, [])


class ArgocdTest(unittest.TestCase):
    provider = REGISTRY["argocd"]

    @staticmethod
    def app_payload(health="Healthy", sync="Synced", phase=None):
        status = {
            "health": {"status": health},
            "sync": {"status": sync},
            "reconciledAt": "2026-08-18T12:00:00Z",
        }
        if phase:
            status["operationState"] = {
                "phase": phase,
                "finishedAt": "2026-08-18T11:00:00Z",
            }
        return {"status": status}

    def test_healthy_and_synced_is_green(self):
        ctx = FakeCtx(self.app_payload())
        row = self.provider.fetch(
            {"server": "https://argo.example.com", "app": "shop", "token": "jwt"}, ctx
        )
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["detail"], "Healthy · Synced")
        self.assertEqual(row["url"], "https://argo.example.com/applications/shop")
        self.assertEqual(ctx.requests[0]["headers"]["Authorization"], "Bearer jwt")
        self.assertEqual(row["finished_at"], NOON)

    def test_status_mapping(self):
        cases = [
            (dict(health="Healthy", sync="OutOfSync"), "warning"),
            (dict(health="Degraded"), "failed"),
            (dict(health="Missing"), "failed"),
            (dict(health="Progressing"), "running"),
            (dict(health="Suspended"), "warning"),
            (dict(health="Unknown"), "unknown"),
            (dict(phase="Running"), "running"),
            (dict(phase="Failed"), "failed"),
            (dict(phase="Error"), "failed"),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                row = self.provider.fetch(
                    {"server": "https://a.example.com", "app": "x"},
                    FakeCtx(self.app_payload(**kwargs)),
                )
                self.assertEqual(row["status"], expected)

    def test_insecure_flag_passes_through(self):
        ctx = FakeCtx(self.app_payload())
        self.provider.fetch(
            {"server": "https://a.example.com", "app": "x", "insecure": True}, ctx
        )
        self.assertTrue(ctx.requests[0]["insecure"])

    def test_missing_config_fails(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({"server": "https://a.example.com"}, FakeCtx())
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({"app": "x"}, FakeCtx())


class JenkinsTest(unittest.TestCase):
    provider = REGISTRY["jenkins"]

    @staticmethod
    def build_payload(**overrides):
        build = {
            "result": "SUCCESS",
            "building": False,
            "number": 42,
            "fullDisplayName": "my-job #42",
            "timestamp": 1755518000000,
            "duration": 60000,
            "url": "https://jenkins.example.com/job/my-job/42/",
        }
        build.update(overrides)
        return build

    def test_success_build(self):
        ctx = FakeCtx(self.build_payload())
        row = self.provider.fetch(
            {
                "base_url": "https://jenkins.example.com",
                "job": "folder/my-job",
                "username": "me",
                "token": "apitoken",
            },
            ctx,
        )
        self.assertEqual(row["status"], "success")
        self.assertEqual(row["detail"], "my-job #42")
        self.assertEqual(row["finished_at"], 1755518060)
        self.assertIn(
            "/job/folder/job/my-job/lastBuild/api/json", ctx.requests[0]["url"]
        )
        self.assertTrue(
            ctx.requests[0]["headers"]["Authorization"].startswith("Basic ")
        )

    def test_result_mapping(self):
        cases = [
            ({"building": True, "result": None}, "running"),
            ({"result": "FAILURE"}, "failed"),
            ({"result": "UNSTABLE"}, "warning"),
            ({"result": "ABORTED"}, "canceled"),
            ({"result": "NOT_BUILT"}, "unknown"),
            ({"result": None}, "pending"),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                row = self.provider.fetch(
                    {"base_url": "https://j.example.com", "job": "x"},
                    FakeCtx(self.build_payload(**overrides)),
                )
                self.assertEqual(row["status"], expected)

    def test_running_build_has_no_finished_at(self):
        row = self.provider.fetch(
            {"base_url": "https://j.example.com", "job": "x"},
            FakeCtx(self.build_payload(building=True, result=None)),
        )
        self.assertIsNone(row["finished_at"])

    def test_token_without_username_fails(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch(
                {"base_url": "https://j.example.com", "job": "x", "token": "t"},
                FakeCtx(),
            )

    def test_missing_config_fails(self):
        with self.assertRaises(FakeCtx.Fail):
            self.provider.fetch({"job": "x"}, FakeCtx())


if __name__ == "__main__":
    unittest.main()
