"""Run the workflow shell steps against a local commit-status store and real Git history."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

from test_stringline import EXAMPLE, ROOT, commit, git, script


TEMPLATE = ROOT / "src/stringline/data/template/.github/workflows/stringline.yml"
CORE = ROOT / ".github/workflows/ci.yml"


class WaiverWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "estate"
        shutil.copytree(EXAMPLE, self.repo)
        self.base = commit(self.repo)
        self.exports = self.tmp / "exports"
        self.env = dict(PATH=f"{self.tmp}:{os.environ['PATH']}", GITHUB_EVENT_NAME="pull_request",
                        GITHUB_ENV=str(self.exports), GITHUB_REPOSITORY="acme/estate", HEAD_REPO="acme/estate",
                        HAS_LABEL="true", PR_BASE=self.base, PR_HEAD=self.base, PR_NUMBER="17",
                        REVIEWER="reviewer", WAIVER_RESULT="skipped", STORE=str(self.tmp))
        script(self.tmp / "gh", """#!/bin/bash
set -eu
if [[ "$*" == "api --method POST repos/acme/estate/statuses/$PR_HEAD -f state=success -f context=stringline/waiver/pr-$PR_NUMBER -f description=schema-change-reviewed added by reviewer --silent" ]]; then
  printf '[[{"context":"stringline/waiver/pr-%s","state":"success"}]]' "$PR_NUMBER" > "$STORE/$PR_HEAD"
elif [[ "$*" == "api --paginate --slurp repos/acme/estate/commits/$PR_HEAD/statuses?per_page=100" ]]; then
  if [[ -f "$STORE/$PR_HEAD" ]]; then cat "$STORE/$PR_HEAD"; else echo '[[]]'; fi
else
  exit 1
fi
""")

    def steps(self, job):
        return yaml.safe_load(TEMPLATE.read_text())["jobs"][job]["steps"]

    def run_step(self, step, **env):
        self.exports.write_text("")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=self.repo,
                                env=self.env | env, text=True, capture_output=True)
        return result, dict(line.split("=", 1) for line in self.exports.read_text().splitlines())

    def select(self, **env):
        return self.run_step(next(s for s in self.steps("check") if "WAIVER_RESULT" in s.get("env", {})), **env)

    def test_job_permissions_conditions_and_copies(self):
        jobs = yaml.safe_load(TEMPLATE.read_text())["jobs"]
        writer, reader = jobs["waiver"], jobs["check"]
        self.assertEqual(writer["permissions"], {"statuses": "write"})
        self.assertEqual(len(writer["steps"]), 1)
        self.assertNotIn("uses", writer["steps"][0])
        self.assertEqual(writer["steps"][0]["env"]["PR_HEAD"], "${{ github.event.pull_request.head.sha }}")
        self.assertEqual(writer["steps"][0]["env"]["REVIEWER"], "${{ github.event.sender.login }}")
        for condition in ("github.event_name == 'pull_request'", "github.event.action == 'labeled'",
                          "github.event.label.name == 'schema-change-reviewed'",
                          "github.event.pull_request.head.repo.full_name == github.repository"):
            self.assertIn(condition, writer["if"])
        self.assertEqual(reader["needs"], "waiver")
        self.assertEqual(reader["if"], "always()")
        self.assertEqual(reader["permissions"], {"contents": "read", "statuses": "read"})
        core = yaml.safe_load(CORE.read_text())["jobs"]
        self.assertEqual(core["waiver"], writer)
        self.assertEqual(core["check"]["steps"][:2], reader["steps"][:2])
        self.assertEqual((EXAMPLE / ".github/workflows/stringline.yml").read_text(),
                         TEMPLATE.read_text().replace("@STRINGLINE_DIR@", "."))

    def test_label_must_match_current_commit_and_pull_request(self):
        result, _ = self.run_step(self.steps("waiver")[0])
        self.assertEqual(result.returncode, 0, result.stderr)
        result, exports = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports, {"BASE_REF": self.base, "SCHEMA_CHANGE_REVIEWED": "1"})
        (self.repo / "change").touch()
        head = commit(self.repo)
        for override in ({"PR_HEAD": head}, {"PR_NUMBER": "18"}):
            result, exports = self.select(**override)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.rstrip().endswith("remove it and add it again"))
            self.assertEqual(exports, {})
        for override in ({"HAS_LABEL": "false"}, {"HEAD_REPO": "acme/fork"}):
            result, exports = self.select(**override)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(exports["SCHEMA_CHANGE_REVIEWED"], "0")

    def test_unavailable_review_fails_closed(self):
        for state in ("failure", "cancelled"):
            result, exports = self.select(WAIVER_RESULT=state, HAS_LABEL="false")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(exports, {})
        script(self.tmp / "gh", '#!/bin/sh\necho \'[[{"context":"stringline/waiver/pr-17","state":"success"}]]\'\nexit 1\n')
        result, exports = self.select()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(exports, {})

    def check_cli(self, exports):
        return subprocess.run([sys.executable, "-m", "stringline.cli", "check", "--json", "--base", exports["BASE_REF"]],
                              cwd=self.repo, env=os.environ | exports, capture_output=True, text=True)

    def test_push_fallback_reports_clean_head(self):
        for before in ("0" * 40, "", "a" * 40, git(self.repo, "rev-parse", "HEAD^{tree}")):
            result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE=before)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(exports, {"BASE_REF": "HEAD", "SCHEMA_CHANGE_REVIEWED": "1"})
            checked = self.check_cli(exports)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("SL-GIT-004", checked.stdout)

    def test_clean_note_tracks_the_index_and_working_tree(self):
        def codes():
            result = self.check_cli({"BASE_REF": "HEAD"})
            self.assertEqual(result.returncode, 0, result.stderr)
            return {item["code"] for item in json.loads(result.stdout)}

        self.assertIn("SL-GIT-004", codes())
        path = self.repo / "notes.txt"
        path.touch()
        self.assertNotIn("SL-GIT-004", codes())
        git(self.repo, "add", path.name)
        self.assertNotIn("SL-GIT-004", codes())
        commit(self.repo)
        self.assertIn("SL-GIT-004", codes())
        path.write_text("changed")
        self.assertNotIn("SL-GIT-004", codes())

    def test_push_reports_the_reviewed_change(self):
        event = self.repo / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("x-personal-data: indirect", "x-personal-data: none", 1))
        commit(self.repo)
        result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = self.check_cli(exports)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn(("SL-EVO-002", "note"), {(d["code"], d["severity"]) for d in json.loads(checked.stdout)})

    def test_force_push_compares_the_replaced_commit(self):
        git(self.repo, "checkout", "-qb", "old-tip")
        original = self.repo / "events/commerce/order.placed.v1.schema.yaml"
        original.with_name("order.placed.v2.schema.yaml").write_bytes(original.read_bytes())
        api = self.repo / "services/old/openapi.yaml"
        api.parent.mkdir()
        api.touch()
        before = commit(self.repo)
        git(self.repo, "checkout", "--detach", self.base)
        result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE=before)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports["BASE_REF"], before)
        checked = self.check_cli(exports)
        self.assertEqual(checked.returncode, 1, checked.stderr)
        self.assertIn("SL-EVO-003", {d["code"] for d in json.loads(checked.stdout)})
        checked = subprocess.run(["make", "openapi", f"BASE_REF={before}", "VACUUM=true", "STRINGLINE=true", "OASDIFF=true"],
                                 cwd=self.repo, env=os.environ | exports, capture_output=True, text=True)
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("Removed API: services/old/openapi.yaml", checked.stdout)
