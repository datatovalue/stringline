"""Run the workflow shell steps against a local commit-status store and real Git history."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

from stringline.cli import compared_file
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
                        HAS_LABEL="true", PR_BASE=self.base, PR_BASE_REF="main", PR_HEAD=self.base, PR_NUMBER="17",
                        REVIEWER="reviewer", WAIVER_RESULT="skipped", STORE=str(self.tmp), GITHUB_REF_NAME="main")
        self.current_pr(self.base, ["schema-change-reviewed"])
        script(self.tmp / "sleep", "#!/bin/sh\nexit 0\n")
        script(self.tmp / "gh", """#!/bin/bash
set -eu
statuses='^api --paginate --slurp repos/acme/estate/commits/([0-9a-f]{40})/statuses[?]per_page=100$'
pulls='^api --paginate --slurp repos/acme/estate/commits/([0-9a-f]{40})/pulls[?]per_page=100$'
if [[ "$*" == "api --method POST repos/acme/estate/statuses/$PR_HEAD -f state=success -f context="*" -f description=schema-change-reviewed added by reviewer --silent" ]]; then
  jq -n --arg context "${8#context=}" '[[{context:$context, state:"success", creator:{login:"github-actions[bot]"}}]]' > "$STORE/status.tmp"
  mv "$STORE/status.tmp" "$STORE/$PR_HEAD"
elif [[ "$*" == "api repos/acme/estate/pulls/$PR_NUMBER" ]]; then
  cat "$STORE/pull"
elif [[ "$*" =~ $statuses ]]; then
  if [[ -f "$STORE/${BASH_REMATCH[1]}" ]]; then cat "$STORE/${BASH_REMATCH[1]}"; else echo '[[]]'; fi
  # A test hook: the label goes away while the check reads the status.
  if [[ -f "$STORE/unlabel" ]]; then cp "$STORE/unlabel" "$(echo "$STORE"/pulls-*)"; fi
elif [[ "$*" =~ $pulls ]]; then
  if [[ -f "$STORE/pulls-${BASH_REMATCH[1]}" ]]; then jq -s . "$STORE/pulls-${BASH_REMATCH[1]}"; else echo '[[]]'; fi
else
  exit 1
fi
""")

    def current_pr(self, head, labels, target="main"):
        (self.tmp / "pull").write_text(json.dumps({"head": {"sha": head}, "base": {"ref": target},
                                                  "labels": [{"name": label} for label in labels]}))

    def steps(self, job):
        return yaml.safe_load(TEMPLATE.read_text())["jobs"][job]["steps"]

    def run_step(self, step, **env):
        exports = Path(env.get("GITHUB_ENV", self.exports))
        exports.write_text("")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=self.repo,
                                env=self.env | env, text=True, capture_output=True)
        return result, dict(line.split("=", 1) for line in exports.read_text().splitlines())

    def select(self, **env):
        return self.run_step(next(s for s in self.steps("check") if "WAIVER_RESULT" in s.get("env", {})), **env)

    def test_job_permissions_conditions_and_copies(self):
        workflow = yaml.load(TEMPLATE.read_text(), Loader=yaml.BaseLoader)
        self.assertIn("edited", workflow["on"]["pull_request"]["types"])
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
        self.assertEqual(reader["permissions"], {"contents": "read", "statuses": "read", "pull-requests": "read"})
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
            self.current_pr(override.get("PR_HEAD", self.base), ["schema-change-reviewed"])
            result, exports = self.select(**override)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.rstrip().endswith("remove it and add it again"))
            self.assertEqual(exports, {})
        result, exports = self.select(HEAD_REPO="acme/fork")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports["SCHEMA_CHANGE_REVIEWED"], "0")

    def test_status_creator_must_be_the_actions_bot(self):
        self.assertEqual(self.run_step(self.steps("waiver")[0])[0].returncode, 0)
        status = json.loads((self.tmp / self.base).read_text())[0][0]
        for login in ("reviewer", "other-app[bot]", None):
            with self.subTest(login=login):
                status["creator"]["login"] = login
                (self.tmp / self.base).write_text(json.dumps([[status]]))
                result, exports = self.select()
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.rstrip().endswith("remove it and add it again"))
                self.assertEqual(exports, {})

    def test_retarget_requires_new_review(self):
        self.assertEqual(self.run_step(self.steps("waiver")[0])[0].returncode, 0)
        self.current_pr(self.base, ["schema-change-reviewed"], target="release/stable")
        result, exports = self.select()
        self.assertNotEqual(result.returncode, 0, "rerun of an event with the old target")
        self.assertEqual(exports, {})
        result, exports = self.select(PR_BASE_REF="release/stable")
        self.assertNotEqual(result.returncode, 0, "review recorded on the old target")
        self.assertTrue(result.stderr.rstrip().endswith("remove it and add it again"))
        self.assertEqual(exports, {})

    def test_check_can_read_a_later_sibling_waiver(self):
        # Let the sibling write only after the reader has seen an empty status list.
        waiting = self.tmp / "waiting"
        script(self.tmp / "sleep", '#!/bin/sh\ntouch "$STORE/waiting"\n/bin/sleep 0.1\n')
        with ThreadPoolExecutor(max_workers=1) as pool:
            reader = pool.submit(self.select)
            for _ in range(500):
                if waiting.exists() or reader.done():
                    break
                time.sleep(0.01)
            self.assertTrue(waiting.exists(), "reader finished without waiting for the writer")
            writer, _ = self.run_step(self.steps("waiver")[0], GITHUB_ENV=str(self.tmp / "sibling-exports"))
            self.assertEqual(writer.returncode, 0, writer.stderr)
            result, exports = reader.result(timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports["SCHEMA_CHANGE_REVIEWED"], "1")

    def test_rerun_after_label_removal(self):
        self.assertEqual(self.run_step(self.steps("waiver")[0])[0].returncode, 0)
        self.current_pr(self.base, ["other-label"])
        result, exports = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports["SCHEMA_CHANGE_REVIEWED"], "0")

    def test_old_event_after_new_head(self):
        self.assertEqual(self.run_step(self.steps("waiver")[0])[0].returncode, 0)
        (self.repo / "change").touch()
        self.current_pr(commit(self.repo), ["schema-change-reviewed"])
        result, exports = self.select()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("head has changed", result.stderr)
        self.assertEqual(exports, {})

    def test_git_trace_on_clean_tree(self):
        result = self.check_cli({"BASE_REF": "HEAD", "GIT_TRACE": "1"})
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("SL-GIT-004", result.stdout)
        directory = self.repo / "unreadable"
        directory.mkdir()
        (directory / "file").touch()
        directory.chmod(0)
        self.addCleanup(directory.chmod, 0o700)
        if not os.access(directory, os.R_OK):
            result = self.check_cli({"BASE_REF": "HEAD", "GIT_TRACE": "1"})
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("SL-GIT-003", result.stdout)

    def test_unavailable_review_fails_closed(self):
        self.assertEqual(self.run_step(self.steps("waiver")[0])[0].returncode, 0)
        (self.tmp / "pull").write_text(json.dumps({"head": {"sha": self.base}, "base": {"ref": "main"}}))
        result, exports = self.select()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(exports, {})
        self.current_pr(self.base, ["schema-change-reviewed"])
        for state in ("failure", "cancelled"):
            result, exports = self.select(WAIVER_RESULT=state)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(exports, {})
        script(self.tmp / "gh", """#!/bin/sh
if [ "$2" = "repos/acme/estate/pulls/$PR_NUMBER" ]; then cat "$STORE/pull"; exit; fi
cat "$STORE/$PR_HEAD"
exit 1
""")
        result, exports = self.select()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(exports, {})

    def check_cli(self, exports, *args):
        return subprocess.run([sys.executable, "-m", "stringline.cli", "check", *args, "--json", "--base", exports["BASE_REF"]],
                              cwd=self.repo, env=os.environ | exports, capture_output=True, text=True)

    def test_push_without_a_comparable_base(self):
        result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE="0" * 40)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports, {"BASE_REF": "HEAD", "SCHEMA_CHANGE_REVIEWED": "0"})
        self.assertIn("nothing to compare", result.stderr)
        checked = self.check_cli(exports)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("SL-GIT-004", checked.stdout)
        human = subprocess.run([sys.executable, "-m", "stringline.cli", "check", "--base", "HEAD"], cwd=self.repo,
                               env=os.environ, capture_output=True, text=True)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("breaking changes not compared: base is HEAD", human.stdout)
        self.assertNotIn("event compatibility", human.stdout)
        for before in ("", "HEAD", "a" * 40, git(self.repo, "rev-parse", "HEAD^{tree}")):
            with self.subTest(before=before):
                result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE=before)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Cannot compare", result.stderr)
                self.assertEqual(exports, {})

    def test_a_base_without_a_manifest_compares_what_it_holds(self):
        def check(placeholders, schema):
            repo = Path(tempfile.mkdtemp(dir=self.tmp)) / "estate"
            for name in placeholders:
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                if name == "sinks/prior.yaml":
                    (repo / name).symlink_to("elsewhere.yaml")
                else:
                    (repo / name).touch()
            if schema:
                shutil.copytree(EXAMPLE / "events", repo / "events", dirs_exist_ok=True)
            commit(repo, "before the manifest")
            for name in placeholders:
                (repo / name).unlink()
            shutil.copytree(EXAMPLE, repo, dirs_exist_ok=True)
            commit(repo)
            return subprocess.run([sys.executable, "-m", "stringline.cli", "check", "--base", "HEAD~1"], cwd=repo,
                                  env=os.environ, capture_output=True, text=True)

        # None of these is compared: a placeholder, a shared schema, a file at the wrong depth, an event file
        # without a major, an OpenAPI document outside --full, a symbolic link.
        placeholders = ["events/.gitkeep", "services/README.md", "events/_shared/money.schema.yaml",
                        "services/example/sinks/mock.yaml", "events/commerce/order.placed.schema.yaml",
                        "services/checkout/openapi.yaml", "sinks/prior.yaml"]
        for placeholder in placeholders:
            with self.subTest(placeholder):
                result = check([placeholder], schema=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("SL-GIT-002", result.stderr)
                self.assertIn("breaking changes not compared", result.stdout)
        result = check(placeholders, schema=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("SL-GIT-002", result.stderr)
        self.assertIn("event compatibility", result.stdout)

    def test_a_base_without_a_manifest_and_files_since_removed(self):
        event, contract = "events/commerce/order.placed.v1.schema.yaml", "contracts/commerce/orders.odcs.yaml"

        def codes(held, link):
            """The Git and evolution codes of the example against a base of held, {path: the example file in it}."""
            repo = Path(tempfile.mkdtemp(dir=self.tmp)) / "estate"
            for name, source in held.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                if link:
                    (repo / name).symlink_to("elsewhere.yaml")
                else:
                    shutil.copy(EXAMPLE / source, repo / name)
            commit(repo, "before the manifest")
            for name in held:
                (repo / name).unlink()
            shutil.copytree(EXAMPLE, repo, dirs_exist_ok=True)
            commit(repo)
            result = subprocess.run([sys.executable, "-m", "stringline.cli", "check", "--base", "HEAD~1", "--json"],
                                    cwd=repo, env=os.environ | {"SCHEMA_CHANGE_REVIEWED": "0"}, capture_output=True, text=True)
            return {d["code"] for d in json.loads(result.stdout) if d["code"].startswith(("SL-GIT", "SL-EVO"))}

        shipped = "order.shipped.v1.schema.yaml"
        for name, held, link, expected in (
                ("event major", {f"events/commerce/{shipped}": event}, False, {"SL-EVO-003"}),
                ("linked event major", {f"events/commerce/{shipped}": event}, True, {"SL-EVO-003"}),
                ("nested event file", {f"events/commerce/old/{shipped}": event}, False, {"SL-EVO-003"}),
                ("contract at its path", {contract: contract}, False, set()),
                ("renamed contract", {"contracts/commerce/old.odcs.yaml": contract}, False, {"SL-GIT-002"}),
                ("sink at its path", {"sinks/crm.yaml": "sinks/crm.yaml"}, False, set()),
                ("renamed sink", {"sinks/old.yaml": "sinks/crm.yaml"}, False, {"SL-GIT-002"})):
            with self.subTest(name):
                self.assertEqual(codes(held, link), expected)
        # check --full reports a removed contract or OpenAPI document, also one that was a link at the base.
        for name in ("contracts/commerce/old.odcs.yaml", "services/old/openapi.yaml"):
            for link in (False, True):
                with self.subTest(name, link=link):
                    self.assertTrue(compared_file(EXAMPLE, Path(name), link, full=True))
                    self.assertFalse(compared_file(EXAMPLE, Path(name), link, full=False))

    def lower_label(self):
        event = self.repo / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("x-personal-data: indirect", "x-personal-data: none", 1))

    def merged_pull_request(self, how="squash"):
        """Review a branch that lowers a label, merge it into main as GitHub would, and return the merge commit."""
        git(self.repo, "checkout", "-qb", "feature")
        self.lower_label()
        head = commit(self.repo, "lower label")
        git(self.repo, "checkout", "-q", "--detach", self.base)
        if how == "squash":
            git(self.repo, "merge", "-q", "--squash", "feature")
            merged = commit(self.repo, "squashed")
        else:
            git(self.repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
            merged = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.run_step(self.steps("waiver")[0], PR_HEAD=head)[0].returncode, 0)
        self.pull = {"number": 17, "merged_at": "2026-12-22T00:00:00Z", "merge_commit_sha": merged,
                     "base": {"ref": "main"}, "head": {"sha": head, "repo": {"full_name": "acme/estate"}},
                     "labels": [{"name": "schema-change-reviewed"}]}
        self.pulls(merged, [self.pull])
        return head, merged

    def pulls(self, sha, *pages):
        """Store the pull requests GitHub lists for sha, one JSON document per page."""
        (self.tmp / f"pulls-{sha}").write_text("\n".join(map(json.dumps, pages)))

    def push(self, reviewed):
        result, exports = self.select(GITHUB_EVENT_NAME="push", BEFORE=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(exports["SCHEMA_CHANGE_REVIEWED"], str(int(reviewed)), result.stderr)
        checked = self.check_cli(exports)
        self.assertEqual(checked.returncode, 0 if reviewed else 1, checked.stdout + checked.stderr)
        self.assertIn(("SL-EVO-002", "note" if reviewed else "error"),
                      {(d["code"], d["severity"]) for d in json.loads(checked.stdout)})
        return result

    def test_push_of_a_reviewed_pull_request(self):
        for how in ("squash", "merge"):
            with self.subTest(how=how):
                self.setUp()
                self.merged_pull_request(how)
                self.assertIn("Reviewed in pull request #17", self.push(reviewed=True).stderr)

    def test_push_review_needs_one_verified_merged_pull_request(self):
        def changed(**fields):
            return lambda pull: [pull | fields]

        cases = {
            "direct push": lambda pull: [],
            "label removed": changed(labels=[]),
            "not merged": changed(merged_at=None),
            "other merge commit": changed(merge_commit_sha="b" * 40),
            "other target": changed(base={"ref": "release"}),
            "fork": lambda pull: [pull | {"head": pull["head"] | {"repo": {"full_name": "acme/fork"}}}],
            "deleted fork": lambda pull: [pull | {"head": pull["head"] | {"repo": None}}],
            "two pull requests": lambda pull: [pull, pull | {"number": 18}],
            "two pull requests on two pages": lambda pull: ([pull], [pull | {"number": 18}]),
            "not a list": lambda pull: pull,
        }
        for name, pulls in cases.items():
            with self.subTest(name):
                self.setUp()
                _, merged = self.merged_pull_request()
                pages = pulls(self.pull)
                self.pulls(merged, *(pages if isinstance(pages, tuple) else (pages,)))
                self.assertIn("No reviewed pull request", self.push(reviewed=False).stderr)

    def test_push_review_needs_the_waiver_status(self):
        for login in ("reviewer", None):
            with self.subTest(login=login):
                self.setUp()
                head, _ = self.merged_pull_request()
                status = json.loads((self.tmp / head).read_text())
                status[0][0]["creator"]["login"] = login
                (self.tmp / head).write_text(json.dumps(status))
                self.push(reviewed=False)
        with self.subTest("missing"):
            self.setUp()
            head, _ = self.merged_pull_request()
            (self.tmp / head).unlink()
            self.push(reviewed=False)
        with self.subTest("newer failure"):
            self.setUp()
            head, _ = self.merged_pull_request()
            status = json.loads((self.tmp / head).read_text())
            status[0].insert(0, status[0][0] | {"state": "failure"})
            (self.tmp / head).write_text(json.dumps(status))
            self.push(reviewed=False)
        for change in ({"labels": []}, {"head": {"sha": "c" * 40, "repo": {"full_name": "acme/estate"}}}):
            with self.subTest("changed while reading the status", change=change):
                self.setUp()
                self.merged_pull_request()
                (self.tmp / "unlabel").write_text(json.dumps([self.pull | change]))
                self.push(reviewed=False)
        with self.subTest("other pull request"):
            self.setUp()
            _, merged = self.merged_pull_request()
            self.pulls(merged, [self.pull | {"number": 18}])
            self.push(reviewed=False)

    def test_push_review_fails_closed_when_github_fails(self):
        self.merged_pull_request()
        shutil.move(self.tmp / "gh", self.tmp / "gh-ok")
        for failing in ("statuses", "pulls", ""):
            with self.subTest(failing=failing or "all"):
                # Print what GitHub returned, then fail, as gh does when a later page fails.
                script(self.tmp / "gh", f'#!/bin/bash\n"$STORE/gh-ok" "$@" || exit\n[[ "$*" != *"{failing}"* ]]\n'
                       if failing else "#!/bin/sh\nexit 1\n")
                self.push(reviewed=False)

    def test_push_of_several_commits_is_not_reviewed(self):
        _, merged = self.merged_pull_request()
        (self.repo / "later").touch()
        later = commit(self.repo, "later")
        self.pulls(later, [self.pull | {"merge_commit_sha": later}])
        self.push(reviewed=False)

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
        stubs = dict.fromkeys(["VACUUM", "OASDIFF", "DATACONTRACT", "CEDAR", "OSSIE"], "true")
        checked = self.check_cli(exports | stubs, "--full")
        self.assertEqual(checked.returncode, 1)
        self.assertIn(("SL-TOOL-001", "services/old/openapi.yaml"),
                      {(d["code"], d["file"]) for d in json.loads(checked.stdout)})
