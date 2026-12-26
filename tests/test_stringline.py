"""Unit tests for the packaged core: vendored schemas, version pin, init and agent install."""
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import hashlib
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import itertools
import json
from importlib.metadata import metadata
from importlib.resources import files
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from jsonschema import Draft202012Validator
import yaml

import stringline
from stringline import agents, checker, federation
from stringline.checker import PIN, check, dumps
from stringline.cli import init, main, rendered, run
from stringline.diagnostics import CODES
from stringline.event_schema import compatibility, resolved, schema_errors

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "examples/commerce"
# Make's own variables and those the estate Makefile takes from the environment: a caller's
# `make check CEDAR=…` exports them, and an estate make must not inherit them.
MAKE_OVERRIDES = {"MAKEFLAGS", "MAKELEVEL", "MFLAGS", "CEDAR", "OASDIFF", "VACUUM", "DATACONTRACT", "OSSIE",
                  "CEDAR_DIR", "OASDIFF_DIR", "VACUUM_DIR",
                  *re.findall(r"^([A-Z_]+) \?=", (files("stringline") / "data/template/Makefile").read_text(), re.MULTILINE)}


def snapshot(root):
    """Every entry under root with its mode and its link target or bytes."""
    return {str(path.relative_to(root)): (stat.S_IMODE(path.lstat().st_mode), os.readlink(path) if path.is_symlink()
                                           else path.read_bytes() if path.is_file() else None) for path in root.rglob("*")}


def place(text, marker):
    """Where the last marker in text starts, as YAML messages give it."""
    at = text.rindex(marker)
    return f"line {text.count(chr(10), 0, at) + 1}, column {at - text.rfind(chr(10), 0, at)}"


def git(repo, *args, data=None):
    """Run Git in repo as a test user; return what it prints."""
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          input=data, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, message="estate"):
    """Commit everything in repo, a new repository if need be; return the commit SHA."""
    if not (repo / ".git").exists():
        git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def script(path, text):
    """Write an executable shell script, making its directory if need be."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def cli(*args, cwd, env=None):
    return subprocess.run([sys.executable, "-m", "stringline.cli", *args], cwd=cwd, capture_output=True, text=True,
                          env=None if env is None else os.environ | env)


class Vendored(unittest.TestCase):
    def test_every_vendored_file_matches_its_versions_sha256(self):
        vendor = files("stringline") / "data" / "vendor"
        header, *rows = (vendor / "VERSIONS").read_text().splitlines()
        self.assertEqual(header.split(" | ")[:3], ["Filename", "Upstream revision", "SHA-256"])
        listed = {row.split(" | ")[0]: row.split(" | ")[2] for row in rows}
        licenses = {"LICENSE-APACHE-2.0", "NOTICE-OSSIE"}
        shipped = {path.relative_to(vendor).as_posix() for path in Path(vendor).rglob("*") if path.is_file()}
        self.assertEqual(shipped - {"VERSIONS"} - licenses, listed.keys())
        for name, sha in listed.items():
            self.assertEqual(hashlib.sha256((vendor / name).read_bytes()).hexdigest(), sha, name)

    def test_the_vendored_ossie_files_share_one_revision(self):
        rows = [row.split(" | ") for row in (files("stringline") / "data/vendor/VERSIONS").read_text().splitlines()]
        revisions = {revision.split()[-1] for name, revision, *_ in rows if name.startswith("ossie/")}
        self.assertEqual(len(revisions), 1, revisions)

    def test_apache_license_and_notice_ship_as_license_files(self):
        shipped = {Path(name).name for name in metadata("stringline").get_all("License-File")}
        self.assertEqual(shipped, {"LICENSE", "LICENSE-APACHE-2.0", "NOTICE-OSSIE"})
        self.assertEqual(metadata("stringline")["License-Expression"], "MIT AND Apache-2.0")


class Validators(unittest.TestCase):
    def test_packaged_meta_schemas_are_valid(self):
        for path in (files("stringline") / "data/meta").iterdir():
            if path.name.endswith(".meta.schema.yaml"):
                with self.subTest(path.name):
                    Draft202012Validator.check_schema(yaml.safe_load(path.read_text()))

    def test_event_meta_schema_accepts_an_omitted_concept_and_requires_a_producer(self):
        path = files("stringline") / "data/meta/x-event.meta.schema.yaml"
        validator = Draft202012Validator(yaml.safe_load(path.read_text()))
        meta = {"category": "domain", "owner": "group:default/shop",
                "producer": "component:shop/checkout", "status": "active"}
        self.assertEqual(list(validator.iter_errors({"x-event": meta})), [])
        self.assertFalse(validator.is_valid({"x-event": meta | {"concept": None}}))
        del meta["producer"]
        self.assertFalse(validator.is_valid({"x-event": meta}))

    def test_the_example_feeds_every_validator(self):
        # The estate Makefile skips a step without files, so an emptied example layer would pass silently.
        inputs = {
            "openapi": ["services/commerce.checkout/openapi.yaml"],
            "events": ["events/_shared.schema.yaml", "events/commerce/order.placed.v1.schema.yaml",
                       "sinks/schemas/segment_spec.order_completed.schema.yaml", "sinks/segment_spec.yaml",
                       "sinks/schemas/crm.order.schema.yaml", "sinks/crm.yaml",
                       "events/fixtures/commerce/order.placed.v1/placed.cloudevent.json"],
            "contracts": ["contracts/commerce/orders.odcs.yaml"],
            "semantic": ["semantic/commerce.ossie.yaml", "semantic/commerce.ontology.yaml", "semantic/commerce.mapping.yaml"],
            "policy": ["policies/commerce.cedar", "policies/schema.cedarschema"],
            "stringline": ["org/catalog-info.yaml", "services/commerce.checkout/catalog-info.yaml"],
            "agent-map": ["AGENTS.md", ".agents/skills/stringline/SKILL.md", ".claude/skills/stringline/SKILL.md"],
        }
        self.assertEqual([f"{step}: {name}" for step, names in inputs.items() for name in names
                          if not (EXAMPLE / name).is_file()], [])


class Docs(unittest.TestCase):
    def test_concepts_lists_every_make_check_step(self):
        steps = ["stringline", "vacuum", "oasdiff", "datacontract", "ossie", "cedar", "agents"]
        section = (ROOT / "docs/concepts.md").read_text().split("## Two checks\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| `([a-z-]+)` \|", section, re.MULTILINE)
        self.assertEqual(rows, steps)

    def test_the_skill_states_the_current_limits(self):
        skill = (files("stringline") / "data/skill/stringline/SKILL.md").read_text()
        limits = " ".join(skill.partition("## Not checked automatically yet")[2].split())
        # Stringline runs no example sink adapter, checks identity pairs and Cedar IDs, and promises no federation date.
        # identity is the only transform the sink meta-schema allows, so the skill offers no other.
        for claim in ("segment_spec", "for any other transform"):
            self.assertNotIn(claim, limits)
        for fact in ("An estate cannot reference another estate; keep `external: {}`.", "Under `property_transform: identity` the pair must also be equal as JSON",
                     "Omit the transform for schema checks alone. Stringline runs no adapter.",
                     "`stringline check` checks policy IDs and references", "`CEDAR=false` skips only that"):
            self.assertIn(fact, limits)

    def test_claims_name_their_scope(self):
        reference = " ".join((ROOT / "docs/reference.md").read_text().split())
        # Beside unevaluated*, a removed type, enum, bound or required entry keeps its own rule.
        self.assertNotIn("this holds for every removed keyword", reference)
        self.assertIn("for each removed assertion without a rule of its own", reference)

    def test_relative_links_resolve(self):
        def anchors(path):
            # GitHub's heading anchors: lowercase, punctuation dropped, spaces as hyphens.
            return {re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
                    for heading in re.findall(r"^#+ (.+)$", path.read_text(), re.MULTILINE)}

        for doc in [ROOT / "README.md", ROOT / "CHANGELOG.md", *(ROOT / "docs").glob("*.md")]:
            # Links outside code blocks and code spans.
            prose = re.sub(r"`[^`]*`", "", re.sub(r"^```.*?^```", "", doc.read_text(), flags=re.MULTILINE | re.DOTALL))
            for target in re.findall(r"\]\(([^)\s]+)\)", prose):
                if re.match(r"[a-z]+:", target):
                    continue
                path, _, anchor = target.partition("#")
                linked = (doc.parent / path) if path else doc
                with self.subTest(doc=doc.name, target=target):
                    self.assertTrue(linked.exists())
                    if anchor:
                        self.assertIn(anchor, anchors(linked))


class Codes(unittest.TestCase):
    # Registered codes that nothing emits any more. A released code keeps its meaning: retire it here, never reuse it.
    RETIRED = frozenset()

    def test_the_source_uses_every_registered_code_and_no_other(self):
        # A registry entry is a quoted code and a colon; any other quoted code is a use.
        source = "".join(line for path in Path(stringline.__file__).parent.glob("*.py")
                         for line in path.read_text().splitlines(keepends=True) if not re.match(r'\s*"SL-[A-Z]+-[0-9]{3}": ', line))
        used = set(re.findall(r'"(SL-[A-Z]+-[0-9]{3})"', source))
        self.assertEqual(used - set(CODES), set(), "used, not registered")
        self.assertEqual(set(CODES) - used - self.RETIRED, set(), "registered, neither used nor retired")
        self.assertEqual(self.RETIRED & used, set(), "retired, still used")
        self.assertLessEqual(self.RETIRED, set(CODES))
        # A code is quoted whole wherever it is used, so the search above misses none: no code is put together.
        self.assertEqual(re.findall(r"""["']SL-(?![A-Z]+-[0-9]{3}\b)[^"'\n]*""", source), [])

    def test_every_code_a_text_names_is_registered(self):
        # The skill, the agent maps, the workflow templates and the docs, whichever exist.
        data = Path(stringline.__file__).parent / "data"
        texts = [*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md"), *EXAMPLE.rglob("*.md"),
                 *(path for path in data.rglob("*") if path.is_file() and "vendor" not in path.parts)]
        self.assertIn(data / "skill/stringline/SKILL.md", texts)
        for path in texts:
            with self.subTest(str(path)):
                self.assertLessEqual(set(re.findall(r"SL-[A-Z]+-[0-9]{3}", path.read_text())), set(CODES))

    def test_the_docs_table_is_the_registry(self):
        reference = ROOT / "docs/reference.md"
        if not reference.is_file():
            self.skipTest("docs/reference.md, which holds the code table, does not exist yet")
        # One row per code, in the registry's order, with the registry's words; Markdown escapes and code spans aside.
        rows = re.findall(r"^\| `(SL-[A-Z]+-[0-9]{3})` \| (.+) \|$", reference.read_text(), re.MULTILINE)
        self.maxDiff = None
        self.assertEqual([(code, re.sub(r"[\\`]", "", meaning)) for code, meaning in rows], list(CODES.items()))


def reported(old, new):
    """What compatibility() reports from old to new, each as (where, message, review)."""
    return [(change.pointer or "", change.message, change.review) for change in compatibility(old, new)]


class Evolution(unittest.TestCase):
    def test_loosening_needs_review_and_breaking_stays_a_failure(self):
        review, incompatible = "requires schema-change-reviewed", "incompatible"
        cases = [
            ({"x-personal-data": "direct"}, True, "lowered x-personal-data (direct -> none)", review),
            ({"type": "string", "format": "date-time"}, {"type": "string"}, "removed format", review),
            ({"type": "string", "pattern": "^a"}, {"type": "string"}, "removed pattern", review),
            ({"const": "a"}, {}, "removed const", review),
            ({"enum": ["a"]}, {}, "removed enum", review),
            ({"type": "string"}, {"type": ["string", "null"]}, 'widened type ("string" -> ["string", "null"])', review),
            ({"type": "integer"}, {"type": "number"}, "widened type", review),
            ({"type": "string"}, {}, "removed type", review),
            ({"maxLength": 5}, {"maxLength": 9}, "loosened maxLength (5 -> 9)", review),
            ({"minimum": 1}, {}, "removed minimum", review),
            ({"required": ["a"], "properties": {"a": {}}}, {"properties": {"a": {}}}, "no longer required: a", review),
            ({"type": "string"}, True, "loosened to true", review),
            (False, {}, "loosened from false", review),
            ({"type": "number"}, {"type": "integer"}, "changed or narrowed type", incompatible),
            ({"type": "string"}, {"type": "string", "format": "email"}, "changed format", incompatible),
            ({"prefixItems": [{}], "items": False}, {"items": False}, "removed prefixItems", incompatible),
            ({"patternProperties": {"^x": {}}, "additionalProperties": False}, {"additionalProperties": False},
             "removed patternProperties", incompatible),
            ({"items": {"type": "string"}, "unevaluatedItems": False}, {"unevaluatedItems": False},
             "removed items", incompatible),
            # Beside contains, an omitted minContains is 1.
            ({"contains": {"type": "integer"}, "minContains": 0}, {"contains": {"type": "integer"}},
             "tightened minContains (0 -> 1)", incompatible),
            ({"contains": {"type": "integer"}, "minContains": 2}, {"contains": {"type": "integer"}},
             "removed minContains", review),
            ({"contains": {"type": "integer"}}, {"contains": {"type": "integer"}, "minContains": 0},
             "loosened minContains (1 -> 0)", review),
            # An added assertion and a boolean that became a number, also nested, are changes.
            ({}, {"const": None}, "changed const", incompatible),
            ({"const": False}, {"const": 0}, "changed const", incompatible),
            ({"const": {"flags": [True]}}, {"const": {"flags": [1]}}, "changed const", incompatible),
        ]
        for old, new, change, kind in cases:
            with self.subTest(old=old, new=new):
                errors = list(compatibility(old, new))
                self.assertEqual(len(errors), 1, errors)
                error = errors[0]
                message = error.message
                self.assertIsNone(error.pointer)
                self.assertTrue(message.startswith(change), message)
                # The review flag picks SL-EVO-002; anything else is SL-EVO-001, an incompatible change.
                self.assertEqual(error.review, kind == review)
                if kind == review:
                    self.assertTrue(message.endswith(review), message)
                else:
                    self.assertNotIn(review, message)

    def test_changes_are_located_by_json_pointer(self):
        # / and ~ in a property name are escaped, as RFC 6901 has it.
        old, new = ({"properties": {"a/b": {"type": type_}, "c~d": {"type": type_}}} for type_ in ("string", "integer"))
        changes = [(change.pointer, change.message) for change in compatibility(old, new)]
        self.assertEqual(changes, [("/properties/a~1b", "changed or narrowed type"),
                                   ("/properties/c~0d", "changed or narrowed type")])

    def test_a_closed_object_takes_the_keys_its_patterns_match(self):
        def closed(patterns, **properties):
            schema = {"type": "object", "additionalProperties": False, "properties": properties}
            return schema | ({"patternProperties": patterns} if patterns is not None else {})

        def added(name, where=""):
            # No pattern is quoted, so a sink diagnostic cannot print one.
            return (where, f"property {name} added to a closed object whose patternProperties admitted it requires "
                    "schema-change-reviewed", True)

        promo, string = {"^promo_": {}}, {"type": "string"}
        cases = [
            # The pattern admitted any value of promo_id; a string schema rejects 1.
            (closed(promo), closed(promo, promo_id=string), [added("promo_id")]),
            (closed({"^promo_": True}), closed({"^promo_": True}, promo_id=string), [added("promo_id")]),
            # Keys match as jsonschema matches them, with re.search: unanchored, anywhere in the name.
            (closed({"promo": {}}), closed({"promo": {}}, last_promo_id=string), [added("last_promo_id")]),
            # A tightening of the pattern's own schema may reject a value; so does a certain narrowing, as on an open
            # object.
            (closed({"^promo_": string}), closed({"^promo_": string}, promo_id=string | {"maxLength": 8}),
             [added("promo_id")]),
            (closed({"^promo_": {"type": "integer"}}), closed({"^promo_": {"type": "integer"}}, promo_id=string),
             [added("promo_id")]),
            # A property added to an open object inside the property's schema may reject a value too.
            (closed({"^promo_": {"type": "object"}}),
             closed({"^promo_": {"type": "object"}}, promo_id={"type": "object", "properties": {"a": string}}),
             [added("promo_id")]),
            # Every pattern that matched applied; one that the property takes nothing from is enough.
            (closed({"^promo_": {"minLength": 1}, "_id$": {}}),
             closed({"^promo_": {"minLength": 1}, "_id$": {}}, promo_id=string), [added("promo_id")]),
            # Nested objects are compared alike, at their own pointer.
            ({"properties": {"cart": closed(promo)}}, {"properties": {"cart": closed(promo, promo_id=string)}},
             [added("promo_id", "/properties/cart")]),
            ({"items": closed(promo)}, {"items": closed(promo, promo_id=string)}, [added("promo_id", "/items")]),
            # A pattern edited or removed beside the property is a change of its own, and the property is compared
            # with the pattern as it was, loosening included.
            (closed({"^promo_": {"type": "integer"}}), closed({"^promo_": {"type": "number"}}, promo_id=True),
             [added("promo_id"), ("", "changed patternProperties; compatibility is not established", False)]),
            (closed({"^promo_": {"type": "integer"}}), closed(None, promo_id=True),
             [added("promo_id"), ("", "removed patternProperties; compatibility is not established", False)]),
            # No pattern matched, so no payload held the key.
            (closed(promo), closed(promo, note=string), []),
            # A false pattern forbade the key.
            (closed({"^promo_": False}), closed({"^promo_": False}, promo_id=string), []),
            (closed({"^promo_": False, "_id$": {}}), closed({"^promo_": False, "_id$": {}}, promo_id=string), []),
            # The property's schema shows no change from the pattern's, or from one of them.
            (closed({"^promo_": string}), closed({"^promo_": string}, promo_id=string), []),
            (closed({"^promo_": string, "_id$": {}}), closed({"^promo_": string, "_id$": {}}, promo_id=string), []),
            # A pattern the change keeps still applies beside the property, so a property that accepts more than it,
            # or only describes or labels the key, takes nothing away.
            (closed({"^promo_": {"type": "integer"}}), closed({"^promo_": {"type": "integer"}}, promo_id=True), []),
            (closed({"^promo_": {"type": "integer"}}), closed({"^promo_": {"type": "integer"}}, promo_id={}), []),
            (closed({"^promo_": string}), closed({"^promo_": string}, promo_id={"description": "A code."}), []),
            (closed({"^promo_": string | {"maxLength": 8}}),
             closed({"^promo_": string | {"maxLength": 8}}, promo_id=string | {"maxLength": 16}), []),
            (closed({"^promo_": {"type": "integer"}}),
             closed({"^promo_": {"type": "integer"}}, promo_id={"type": ["integer", "string"]}), []),
            (closed({"^promo_": {"enum": ["a"]}}), closed({"^promo_": {"enum": ["a"]}}, promo_id={"enum": ["a", "b"]}),
             []),
            (closed({"^promo_": {"x-personal-data": "direct"}}),
             closed({"^promo_": {"x-personal-data": "direct"}}, promo_id={"x-personal-data": "none"}), []),
        ]
        for old, new, changes in cases:
            with self.subTest(old=old, new=new):
                self.assertEqual(reported(old, new), changes)
        # The first case as payloads: what the merge base accepted, the change rejects.
        old, new, _ = cases[0]
        payload = {"promo_id": 1}
        self.assertTrue(Draft202012Validator(old).is_valid(payload))
        self.assertFalse(Draft202012Validator(new).is_valid(payload))
        # And a kept pattern with a property of true: both accept and reject the same payloads.
        old, new = closed({"^promo_": {"type": "integer"}}), closed({"^promo_": {"type": "integer"}}, promo_id=True)
        for payload in ({"promo_id": 1}, {"promo_id": "a"}):
            self.assertEqual(Draft202012Validator(old).is_valid(payload), Draft202012Validator(new).is_valid(payload))

    def test_property_names_that_are_no_strings_do_not_stop_the_comparison(self):
        # YAML reads an unquoted key such as on as True; SL-EVT-007 reports it, and every other change still shows.
        closed = {"type": "object", "additionalProperties": False, "patternProperties": {"^promo_": {}}}
        string, tightened = {"type": "string"}, ("/properties/a", "tightened maxLength (9 -> 5)", False)
        cases = [
            # No pattern matches a key that is no string, as no payload key is one.
            ({**closed, "properties": {"a": {"maxLength": 9}}},
             {**closed, "properties": {"a": {"maxLength": 5}, True: string}}, [tightened]),
            ({**closed, "properties": {}}, {**closed, "properties": {True: string, "promo_id": string}},
             [("", "property promo_id added to a closed object whose patternProperties admitted it requires "
                   "schema-change-reviewed", True)]),
            # Names that do not compare are sorted strings first, also on an open object and where both revisions
            # name them.
            ({"properties": {}}, {"properties": {True: {}, "a": {}}},
             [("", f"property {name} added to an open object requires schema-change-reviewed", True)
              for name in ("a", "True")]),
            ({"properties": {True: {}, "a": {"maxLength": 9}}}, {"properties": {True: {}, "a": {"maxLength": 5}}},
             [tightened]),
            ({"properties": {True: {}, "a": {}}}, {"properties": {}},
             [("", "removed property a", False), ("", "removed property True", False)]),
            ({"properties": {"a": {"maxLength": 9, True: 1}}}, {"properties": {"a": {"maxLength": 5}}},
             [tightened, ("/properties/a", "removed True requires schema-change-reviewed", True)]),
            # Names that compare keep their own order: unquoted 2 and 10 are numbers, and 2 comes first.
            (yaml.safe_load("properties: {10: {}, 2: {}}"), {"properties": {}},
             [("", "removed property 2", False), ("", "removed property 10", False)]),
        ]
        for old, new, changes in cases:
            with self.subTest(old=old, new=new):
                self.assertEqual(reported(old, new), changes)


# How check refuses a schema reference or keyword outside Stringline's JSON Schema subset.
UNSUPPORTED = "is not supported in Stringline estates; use $defs in this file or events/_shared/"


class Estate(unittest.TestCase):
    """Runs the CLI from an unrelated directory, so packaged data cannot come from the cwd."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.addCleanup(os.chdir, Path.cwd())  # run() and in-process checks change it
        self.estate = self.tmp / "estate"
        result = cli("init", str(self.estate), cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)

    def check(self, *args):
        return cli("check", "--root", str(self.estate), *args, cwd=self.tmp)

    @staticmethod
    def errors(result):
        """The error lines of a check, without its notes and warnings, and each without its code."""
        return [re.sub(r"^SL-[A-Z]+-[0-9]{3} ", "", line) for line in result.stderr.splitlines()
                if not line.startswith(("note: ", "warning: "))]

    def make_command(self, *args, env=None):
        """The command line and environment of a top-level make of the estate's Makefile, with this checkout's CLI."""
        outer = {key: value for key, value in os.environ.items() if key not in MAKE_OVERRIDES}
        return ["make", f"STRINGLINE={shlex.quote(sys.executable)} -m stringline.cli", *args], outer | (env or {})

    def make(self, *args, env=None):
        command, environ = self.make_command(*args, env=env)
        return subprocess.run(command, cwd=self.estate, capture_output=True, text=True, env=environ)

    def example(self):
        """Replace the fresh estate with a copy of the example, Makefile included."""
        shutil.rmtree(self.estate)
        shutil.copytree(EXAMPLE, self.estate)

    def pin(self, line):
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace(f'stringline: "{PIN}"', line))

    def test_init_pins_this_release_and_checks_clean(self):
        self.assertIn(f'stringline: "{PIN}"\n', (self.estate / "stringline.yaml").read_text())
        self.assertEqual((self.estate / "requirements-stringline.txt").read_text(),
                         f"stringline=={stringline.__version__}\n")
        self.assertTrue((self.estate / ".github/workflows/stringline.yml").is_file())
        layers = {"org", "services", "events", "contracts"}
        self.assertEqual({path.name for path in self.estate.iterdir() if path.is_dir() and not path.name.startswith(".")},
                         layers)
        for layer in layers:
            self.assertTrue((self.estate / layer / ".gitkeep").is_file())
        # init installs what `stringline agents install --repo` would, after the template's own text.
        template = rendered(files("stringline") / "data/template/AGENTS.md")
        self.assertEqual((self.estate / "AGENTS.md").read_text(), template + "\n" + agents.BLOCK)
        result = cli("agents", "install", "--repo", str(self.estate), "--check", cwd=self.tmp, env={"HOME": str(self.tmp)})
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check: 0 definitions", result.stdout)
        for args in (["--root", "estate", "check"], ["index", "--root", "estate"], ["--root", "estate", "index"]):
            result = cli(*args, cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_make_inherits_no_override_from_the_caller(self):
        names = re.findall(r"^([A-Z_]+) \?=", (self.estate / "Makefile").read_text(), re.MULTILINE)
        self.assertLessEqual({"BASE_REF", "STRINGLINE_SOURCE", "VERBOSE"},
                             set(names))
        with mock.patch.dict(os.environ, {name: "from-the-caller" for name in names}):
            _, environ = self.make_command()
        self.assertEqual([name for name in names if name in environ], [])

    def test_make_index_prints_only_json(self):
        result = self.make("index")
        self.assertEqual(result.returncode, 0, result.stderr)
        index = json.loads(result.stdout)
        self.assertEqual((index["definitions"], [d["code"] for d in index["diagnostics"]]), ({}, ["SL-GIT-001"]))

    def test_make_recipes_are_quiet_unless_verbose(self):
        for verbose in ("0", "1"):
            result = self.make("check", "STRINGLINE=true", f"VERBOSE={verbose}")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual("--full" in result.stdout, verbose == "1")

    @unittest.skipUnless(shutil.which("vacuum"), "requires vacuum")
    def test_the_example_api_lints_without_warnings(self):
        from stringline.full import vacuum
        self.example()
        original = self.estate / "services/commerce.checkout/openapi.yaml"
        api = self.estate / "services/commerce.carts/openapi.yaml"
        api.parent.mkdir()
        api.write_text(original.read_text().replace("  /orders:", "  /cart_orders:"))
        with contextlib.chdir(self.estate):
            (args, _), = vacuum(Path.cwd(), files("stringline") / "data")
            result = subprocess.run(["vacuum", *args, "--fail-severity", "warn"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_workflow_cancels_a_superseded_pull_request_run(self):
        workflow = yaml.safe_load((self.estate / ".github/workflows/stringline.yml").read_text())
        # A sibling event cannot cancel a queued or running waiver. Other PR checks still supersede each other.
        self.assertEqual(workflow["concurrency"], {
            "group": "${{ github.workflow }}-${{ github.event.action == 'labeled' && "
                     "github.event.label.name == 'schema-change-reviewed' && format('waiver-{0}', github.run_id) || "
                     "github.event.pull_request.number || github.run_id }}",
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}"})

    def test_make_install_stringline_installs_the_pinned_core(self):
        # Resolve the example URL against this checkout.
        env = {"UV_TOOL_DIR": str(self.tmp / "tools"), "UV_TOOL_BIN_DIR": str(self.tmp / "bin"), "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": f"url.{ROOT.as_uri()}.insteadOf",
               "GIT_CONFIG_VALUE_0": "https://example.invalid/stringline"}
        result = self.make("install-stringline", "STRINGLINE_SOURCE=git+https://example.invalid/stringline", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([self.tmp / "bin/stringline", "version"], capture_output=True, text=True)
        self.assertEqual(result.stdout, f"stringline {stringline.__version__}\n")

    def test_the_example_runs_when_copied(self):
        self.assertEqual((EXAMPLE / "Makefile").read_text(), rendered(files("stringline") / "data/template/Makefile"))
        self.example()
        result = self.make("check")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_root_is_refused_where_it_does_nothing(self):
        for args in (["init", "other"], ["data-dir"], ["version"]):
            result = cli("--root", str(self.estate), *args, cwd=self.tmp)
            self.assertEqual(result.returncode, 2)
            self.assertIn(f"--root does not apply to {args[0]}", result.stderr)
        self.assertFalse((self.tmp / "other").exists())

    def test_init_adds_missing_files_to_an_existing_repo(self):
        repo = self.tmp / "repo"
        (repo / "events").mkdir(parents=True)
        (repo / "Makefile").write_text("all:\n\techo mine\n")
        (repo / "events/notes.md").write_text("mine\n")
        shutil.copy(self.estate / "AGENTS.md", repo / "AGENTS.md")
        result = cli("init", str(repo), cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], f"init: added the missing files of a Stringline {stringline.__version__} estate to {repo}")
        self.assertIn("added stringline.yaml", lines)
        self.assertIn("added org/.gitkeep", lines)
        self.assertIn("kept AGENTS.md", lines)
        self.assertIn("kept Makefile (differs from the template; merge it by hand)", lines)
        for name in agents.SKILL_DIRS:
            self.assertIn(f"added {name}/{agents.SKILL}", lines)
            self.assertEqual((repo / name / agents.SKILL).read_bytes(), agents.skill())
        self.assertEqual((repo / "Makefile").read_text(), "all:\n\techo mine\n")
        self.assertEqual((repo / "events/notes.md").read_text(), "mine\n")
        # An existing directory needs no .gitkeep.
        self.assertFalse((repo / "events/.gitkeep").exists())
        self.assertTrue((repo / "org/.gitkeep").is_file())
        # A second run adds nothing and keeps everything.
        result = cli("init", str(repo), cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse([line for line in result.stdout.splitlines() if line.startswith("added ")])
        self.assertIn("kept stringline.yaml", result.stdout.splitlines())
        # A file where the estate needs a directory stops init before it writes anything.
        clash = self.tmp / "clash"
        clash.mkdir()
        (clash / "events").write_text("a file\n")
        (clash / "services").symlink_to(self.tmp)
        (clash / ".claude").write_text("a file\n")
        result = cli("init", str(clash), cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        self.assertIn("init: nothing written; ", result.stderr)
        self.assertIn("or the reverse: events, services, .claude", result.stderr)
        self.assertEqual(sorted(p.name for p in clash.iterdir()), [".claude", "events", "services"])
        self.assertFalse((self.tmp / ".gitkeep").exists())

    def test_init_dot_fills_the_callers_directory_in_place(self):
        empty = self.tmp / "empty"
        empty.mkdir(mode=0o700)
        before = empty.stat()
        stringline_ = f"{shlex.quote(sys.executable)} -m stringline.cli"
        # The same shell runs check, so a replaced directory would leave it in a deleted cwd.
        result = subprocess.run(["sh", "-c", f"{stringline_} init . && {stringline_} check"],
                                cwd=empty, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check: 0 definitions", result.stdout)
        after = empty.stat()
        self.assertEqual((after.st_ino, stat.S_IMODE(after.st_mode)), (before.st_ino, 0o700))

    def test_init_failure_leaves_nothing_behind(self):
        real_open = Path.open
        writes = sum(1 for path in self.estate.rglob("*") if path.is_file())

        def fail_on_write(path, mode="r", *args, **kwargs):
            if mode.rstrip("b") in ("w", "x"):
                created.append(path)
                if fail_at in (len(created), path.name):
                    raise OSError("disk full")
            return real_open(path, mode, *args, **kwargs)

        empty = self.tmp / "empty"
        empty.mkdir()
        # A template file, AGENTS.md with its block, and the last skill file.
        for fail_at, name in ((5, None), ("AGENTS.md", "AGENTS.md"), (writes, "SKILL.md")):
            for target in (empty, self.tmp / "new"):
                created = []
                with mock.patch.object(Path, "open", fail_on_write), self.assertRaises(OSError):
                    init(target)
                if name:
                    self.assertEqual(created[-1].name, name)
                self.assertEqual(list(empty.iterdir()), [])
                self.assertFalse((self.tmp / "new").exists())

    def test_init_copies_the_skill_byte_for_byte(self):
        # SKILL.md is not a template: a template token in it stays as written.
        packaged = (files("stringline") / "data/skill/stringline/SKILL.md").read_bytes()
        with mock.patch.dict("stringline.cli.TOKENS", {"make check": "@TOKEN@"}), mock.patch("builtins.print"):
            init(self.tmp / "new")
        self.assertIn("@TOKEN@", (self.tmp / "new/AGENTS.md").read_text())  # the template's AGENTS.md is one
        for name in (".agents", ".claude"):
            self.assertEqual((self.tmp / "new" / name / "skills/stringline/SKILL.md").read_bytes(), packaged)

    def test_make_check_fails_on_a_stale_skill_or_block(self):
        skill, agents_md = self.estate / ".claude/skills/stringline/SKILL.md", self.estate / "AGENTS.md"
        original = {path: path.read_text() for path in (skill, agents_md)}
        result = self.make("check", env={"HOME": str(self.tmp)})
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, before, after, diagnostic in (
            (skill, "estate", "state", f"SL-TPL-001 {skill.relative_to(self.estate)}:"),
            (agents_md, "then implement", "then build", "SL-TOOL-001 agents: AGENTS.md"),
        ):
            with self.subTest(path.name):
                path.write_text(original[path].replace(before, after))
                result = self.make("check", env={"HOME": str(self.tmp)})
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"{diagnostic} differs from Stringline {stringline.__version__}", result.stderr)
                path.write_text(original[path])

    def test_agent_map_accepts_long_or_unlinted_agent_instructions(self):
        agents_md = self.estate / "AGENTS.md"
        with self.subTest("without markdownlint"):
            result = self.make("check", "MARKDOWNLINT=false")
            self.assertEqual(result.returncode, 0, result.stderr)
        with agents_md.open("a") as out:
            out.write("\n" + "- Keep this instruction.\n" * 61)
        with self.subTest("over 60 lines"):
            result = self.make("check", "MARKDOWNLINT=true")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_root_spelling_preserves_ownership_and_confinement(self):
        typed = self.estate.with_name(self.estate.name.upper())
        if not typed.exists() or not typed.samefile(self.estate):
            self.skipTest("requires a case-insensitive volume")
        self.example()
        caller = self.tmp / "caller"
        caller.mkdir()
        ontology = self.estate / "semantic/commerce.ontology.yaml"
        target = self.estate / "model.yaml"
        ontology.rename(target)
        ontology.symlink_to(target.resolve())

        def errors():
            result = cli("check", "--json", "--root", f"../{typed.name}", cwd=caller)
            return result.returncode, [(d["code"], d["file"]) for d in json.loads(result.stdout)
                                       if d["severity"] == "error"]

        self.assertEqual(errors(), (1, [("SL-OWN-004", "model.yaml")]))
        with (self.estate / "CODEOWNERS").open("a") as owners:
            owners.write("/model.yaml @acme/commerce\n")
        self.assertEqual(errors(), (0, []))

    def test_git_lookup_uses_the_estate_relative_path(self):
        self.example()
        caller = self.tmp / "caller"
        caller.mkdir()
        bindir = self.estate / "bin"
        bindir.mkdir()
        (bindir / "git").symlink_to(shutil.which("git"))
        commit(self.estate)
        result = cli("check", "--json", "--root", "../estate", cwd=caller, env={"PATH": "bin"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SL-GIT-004", [d["code"] for d in json.loads(result.stdout)])

    def test_full_compares_the_api_in_a_nested_estate(self):
        self.example()
        git(self.tmp, "init", "-q")
        (self.tmp / "CODEOWNERS").write_text("* @acme/commerce\n")
        commit(self.tmp)
        api = self.estate / "services/commerce.checkout/openapi.yaml"
        api.write_text(api.read_text().split("paths:")[0] + "paths: {}\n")
        result = cli("check", "--full", "--json", str(self.estate), cwd=self.tmp,
                     env={"VACUUM": "true", "DATACONTRACT": "true", "OSSIE": "true", "CEDAR": "true"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        errors = [d for d in json.loads(result.stdout) if d["severity"] == "error"]
        self.assertEqual([(d["code"], d["file"]) for d in errors], [("SL-TOOL-001", str(api.relative_to(self.estate)))])
        self.assertIn("/orders", errors[0]["message"])

    def test_full_bounds_noisy_binary_tool_output(self):
        self.example()
        tool = self.tmp / "vacuum"
        script(tool, "#!/usr/bin/env python3\nimport sys\nsys.stdout.buffer.write(bytes([255]) * 1000000)\nsys.exit(1)\n")
        result = cli("check", "--full", "--json", str(self.estate), cwd=self.tmp,
                     env={"VACUUM": str(tool), "OSSIE": "true", "CEDAR": "true"})
        self.assertEqual(result.returncode, 1, result.stderr)
        errors = [d for d in json.loads(result.stdout) if d["severity"] == "error"]
        self.assertEqual([d["code"] for d in errors], ["SL-TOOL-001"])
        self.assertTrue(errors[0]["message"].endswith("[output truncated]"))
        self.assertLessEqual(len(json.dumps(errors[0]["message"])) - 2, 65536 + len("vacuum exited 1: "))

    def test_full_runs_ossie_with_the_checked_mapping_and_its_siblings(self):
        self.example()
        semantic = self.estate / "semantic"
        mapping = semantic / "commerce.mapping.yaml"
        source = semantic / "archive/source.yaml"
        source.parent.mkdir()
        mapping.rename(source)
        mapping.symlink_to("archive/source.yaml")
        result = self.make("check", "CEDAR=true", "VACUUM=true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ossie: passed", result.stdout)

        # A mapping whose IRI the core rejects must never reach the validator.
        source.write_text(source.read_text().replace("./commerce.ontology.yaml", "./undeclared.yaml"))
        tool = self.tmp / "ossie"
        script(tool, '#!/bin/sh\nfor arg; do case "$arg" in *.mapping.yaml) exit 1;; esac; done\n')
        result = self.make("check", "CEDAR=true", "VACUUM=true", f"OSSIE={tool}")
        self.assertEqual(result.returncode, 2)
        self.assertIn("SL-ONT-006", result.stderr)
        self.assertNotIn("SL-TOOL-", result.stderr)

    def test_review_estate_pipeline_failure(self):
        (self.estate / "estate.mk").write_text("ESTATE_CHECKS := validate-export\nvalidate-export:\n\t@false | cat\n")
        result = self.make("check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("validate-export", result.stderr)

    def test_review_ossie_model_schema_override(self):
        self.example()
        schema = self.tmp / "schema.json"
        schema.write_text('{"type":"object","required":["review_owner"]}')
        result = self.make("check", "CEDAR=true", "VACUUM=true", env={"OSSIE_SCHEMA": str(schema)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("'review_owner' is a required property", result.stderr)

    def test_review_independent_semantic_errors(self):
        self.example()
        model = self.estate / "semantic/commerce.ossie.yaml"
        model.write_text(model.read_text().replace("net_minor", "net_cents"))
        (model.parent / "billing.ontology.yaml").write_text("name: billing\nconcepts: []\n")
        result = self.make("check", "CEDAR=true", "VACUUM=true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SL-ONT-002", result.stderr)
        self.assertIn("orders.net_minor", result.stderr)

    def test_review_semantic_core_diagnostics_match(self):
        self.example()
        for kind in ("ossie", "mapping", "ontology"):
            for entry in ("directory", "dangling"):
                with self.subTest(kind=kind, entry=entry):
                    path = self.estate / f"semantic/{entry}.{kind}.yaml"
                    if entry == "directory":
                        path.mkdir()
                    else:
                        path.symlink_to("missing")
                    plain = self.check("--json")
                    full = cli("check", "--full", "--json", str(self.estate), cwd=self.tmp,
                               env={"VACUUM": "true", "OSSIE": "true", "CEDAR": "true"})
                    if entry == "directory":
                        path.rmdir()
                    else:
                        path.unlink()
                    expected = json.loads(plain.stdout)
                    self.assertIn(("SL-READ-004", str(path.relative_to(self.estate))),
                                  {(d["code"], d["file"]) for d in expected})
                    self.assertEqual(expected, json.loads(full.stdout))

    def test_review_semantic_diagnostic_offsets_match_for_crlf(self):
        self.example()
        path = self.estate / "semantic/billing.ossie.yaml"
        path.write_bytes(b"name: billing\r\nvalue: \x01\n")
        plain = self.check("--json")
        full = cli("check", "--full", "--json", str(self.estate), cwd=self.tmp,
                   env={"VACUUM": "true", "OSSIE": "true", "CEDAR": "true"})
        self.assertEqual(full.returncode, 1)
        self.assertEqual(json.loads(plain.stdout), json.loads(full.stdout))

    def test_review_validator_overrides(self):
        self.example()
        with (self.estate / "CODEOWNERS").open("a") as owners:
            owners.write("/estate.mk @acme/commerce\n")
        commit(self.estate)
        tool = self.tmp / "local validator"
        script(tool, '#!/bin/sh\ntest "$1" = "argument with spaces"\n')
        override = f'{shlex.quote(str(tool))} "argument with spaces"'
        names = ["VACUUM", "OASDIFF", "DATACONTRACT", "OSSIE", "CEDAR"]
        for command in (override, str(tool)):
            with self.subTest(command=command):
                if command == str(tool):
                    script(tool, "#!/bin/sh\nexit 0\n")
                (self.estate / "estate.mk").write_text("".join(f"{name} := {command}\n" for name in names))
                result = self.make("check")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_review_shared_skills(self):
        shared = self.tmp / "shared-skills"
        (self.estate / ".agents/skills").rename(shared)
        shutil.rmtree(self.estate / ".claude/skills")
        for family in (".agents", ".claude"):
            (self.estate / family / "skills").symlink_to(shared, target_is_directory=True)
        result = self.make("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        (shared / "stringline/SKILL.md").write_text("out of date")
        result = self.make("check")
        self.assertNotEqual(result.returncode, 0)
        for family in (".agents", ".claude"):
            self.assertIn(f"SL-TPL-001 {family}/skills/stringline/SKILL.md: differs", result.stderr)
        self.assertIn("update the symlink's source or replace the link", result.stderr)

    def test_contract_diff_uses_the_base_blob_and_disables_inline_references(self):
        self.example()
        path = self.estate / "contracts/commerce/orders.odcs.yaml"
        commit(self.estate)
        path.write_text(path.read_text() + "# current\n")
        tool = self.tmp / "datacontract"
        script(tool, '#!/bin/sh\ntest "$1 $2" = "breaking --no-inline-references" && '
               'test -s "$3" && ! grep -q "^# current" "$3" && grep -q "^# current" "$4"\n')
        result = self.make("check", f"DATACONTRACT={tool}", "VACUUM=true", "OASDIFF=true", "OSSIE=true", "CEDAR=true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("datacontract breaking: passed", result.stdout)

    def test_contract_breaking_requires_a_higher_major_and_review(self):
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace('org: ""', "org: acme"))
        (self.estate / "CODEOWNERS").write_text("* @acme/commerce\n")
        path = self.estate / "contracts/commerce/orders.odcs.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        original = (EXAMPLE / str(path.relative_to(self.estate))).read_text()
        # Keep a real ODCS document without references to other example declarations.
        original = original.split("team:")[0] + "schema: [{name: orders, properties: [{name: id}, {name: total}]}]\n"
        path.write_text(original)
        base = commit(self.estate)
        path.write_text(original.replace("1.0.0", "9.0.0"))
        commit(self.estate)
        tool = self.tmp / "datacontract"
        comparison = """#!/bin/sh
grep -q '^version: 1.0.0$' "$3" && grep -q 'name: total' "$3" &&
    ! grep -q 'name: total' "$4" || exit 2
"""
        report = """\
printf '%s\n' '{"is_breaking":true,"entries":[{"level":"error","message":"removed total"}]}'
exit 1
"""
        script(tool, comparison + report)
        for version, reviewed, severity in (("2.0.0", "1", "note"), ("10.0.0-rc.1", "1", "note"),
                                            ("2.0.0", "0", "error"), ("2.0.0", "true", "error"),
                                            ("1.1.0", "1", "error"), ("0.10.0", "1", "error"),
                                            ("unknown", "1", "error")):
            with self.subTest(version=version, reviewed=reviewed):
                path.write_text(original.replace("1.0.0", version).replace(", {name: total}", ""))
                result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                             env={"DATACONTRACT": str(tool), "SCHEMA_CHANGE_REVIEWED": reviewed})
                self.assertEqual(result.returncode, int(severity == "error"), result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                diagnostics = [d for d in json.loads(result.stdout) if d["code"] == "SL-EVO-012"]
                self.assertEqual(len(diagnostics), 1, result.stdout)
                diagnostic = diagnostics[0]
                self.assertEqual(diagnostic["severity"], severity)
                self.assertEqual(diagnostic["file"], str(path.relative_to(self.estate)))
                for detail in ("1.0.0", version, "removed total", "schema-change-reviewed"):
                    self.assertIn(detail, diagnostic["message"])

        with self.subTest("working-tree version changes while the tool is running"):
            path.write_text(original.replace("1.0.0", "1.1.0").replace(", {name: total}", ""))
            edited = shlex.quote(str(path.with_suffix(".tmp")))
            target = shlex.quote(str(path))
            script(tool, comparison + f"sed 's/^version: .*/version: 2.0.0/' \"$4\" > {edited}\n"
                   f"mv {edited} {target}\n" + report)
            result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                         env={"DATACONTRACT": str(tool), "SCHEMA_CHANGE_REVIEWED": "1"})
            self.assertIn("version: 2.0.0", path.read_text())
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            errors = [d for d in json.loads(result.stdout) if d["severity"] == "error"]
            self.assertEqual([d["code"] for d in errors], ["SL-EVO-012"])
            self.assertIn('"1.0.0" -> "1.1.0"', errors[0]["message"])

        with self.subTest("operational failure even with review and a higher major"):
            path.write_text(original.replace("1.0.0", "2.0.0"))
            script(tool, "#!/bin/sh\necho 'could not read contract' >&2\nexit 1\n")
            result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                         env={"DATACONTRACT": str(tool), "SCHEMA_CHANGE_REVIEWED": "1"})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            errors = [d for d in json.loads(result.stdout) if d["severity"] == "error"]
            self.assertEqual([d["code"] for d in errors], ["SL-TOOL-001"])
            self.assertIn("could not read contract", errors[0]["message"])

        path.write_text(original.replace("1.0.0", "2.0.0").replace(", {name: total}", ""))
        script(tool, """#!/usr/bin/env python3
import json
import sys

entry = {"level": "error", "message": "removed total " + "x" * 100}
print(json.dumps({"entries": [entry] * 1000, "is_breaking": True}, indent=2))
sys.exit(1)
""")
        for reviewed, severity in (("0", "error"), ("1", "note")):
            with self.subTest("large breaking report", reviewed=reviewed):
                result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                             env={"DATACONTRACT": str(tool), "SCHEMA_CHANGE_REVIEWED": reviewed})
                self.assertEqual(result.returncode, int(severity == "error"))
                diagnostic, = json.loads(result.stdout)
                self.assertEqual((diagnostic["code"], diagnostic["severity"]), ("SL-EVO-012", severity))
                message = diagnostic["message"]
                for detail in ('"1.0.0" -> "2.0.0"', "removed total", "[output truncated]"):
                    self.assertIn(detail, message)
                self.assertLessEqual(len(json.dumps(message)) - 2, 64 * 1024 + 128)

        path.write_text(original.replace("1.0.0", '"1.0"'))
        base = commit(self.estate)
        script(tool, "#!/bin/sh\n" + report)
        for version, severity in (("2.0", "note"), ("2.0.0", "note"), ("1.2", "error")):
            with self.subTest("two-component merge-base version", version=version):
                path.write_text(original.replace("1.0.0", json.dumps(version)).replace(", {name: total}", ""))
                result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                             env={"DATACONTRACT": str(tool), "SCHEMA_CHANGE_REVIEWED": "1"})
                diagnostic, = json.loads(result.stdout)
                self.assertEqual((diagnostic["code"], diagnostic["severity"]), ("SL-EVO-012", severity))
                self.assertEqual(result.returncode, int(severity == "error"))
                self.assertIn(f'"1.0" -> "{version}"', diagnostic["message"])

    def test_contract_removal_requires_retirement_at_the_base_and_review(self):
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace('org: ""', "org: acme"))
        folder = self.estate / "contracts/commerce"
        folder.mkdir(parents=True, exist_ok=True)
        retired, active = (folder / f"{status}.odcs.yaml" for status in ("retired", "active"))
        for path, status in ((retired, "retired"), (active, "active")):
            path.write_text(f"apiVersion: v3.2.0\nkind: DataContract\nid: dataset:commerce/{status}\n"
                            f"domain: commerce\nname: {status}\n"
                            f"version: 1.0.0\nstatus: {status}\nschema: [{{name: {status}}}]\n")
        base = commit(self.estate)
        active.write_text(active.read_text().replace("status: active", "status: retired"))
        commit(self.estate)
        retired.unlink()
        active.unlink()
        for reviewed in ("1", "0"):
            with self.subTest(reviewed=reviewed):
                result = cli("check", "--full", "--json", "--base", base, str(self.estate), cwd=self.tmp,
                             env={"DATACONTRACT": "false", "SCHEMA_CHANGE_REVIEWED": reviewed})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                diagnostics = json.loads(result.stdout)
                expected = {"active.odcs.yaml": "error", "retired.odcs.yaml": "note" if reviewed == "1" else "error"}
                self.assertEqual({Path(d["file"]).name: d["severity"] for d in diagnostics if d["code"] == "SL-EVO-013"},
                                 expected)
                for diagnostic in diagnostics:
                    if diagnostic["code"] == "SL-EVO-013":
                        self.assertIn("1.0.0", diagnostic["message"])
                        self.assertIn("removed", diagnostic["message"])

    def test_estate_mk_sets_variables_and_adds_checks(self):
        env = {"HOME": str(self.tmp)}
        # init writes no estate.mk; without one, make runs check, and check runs the standard steps alone.
        self.assertFalse((self.estate / "estate.mk").exists())
        plain = self.make("-n", env=env)
        self.assertEqual(plain.stdout, self.make("-n", "check", env=env).stdout)
        result = self.make("check", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--from "stringline==',
                      self.make("-n", "install-stringline", env=env).stdout)
        # estate.mk sets a default and adds a target that check runs; its own target never becomes the default.
        (self.estate / "estate.mk").write_text(
            "STRINGLINE_SOURCE := vendor/stringline-0.1.0-py3-none-any.whl\nESTATE_CHECKS := generated\n"
            ".PHONY: generated\ngenerated: ; @echo generated files are current\n")
        self.assertIn('--from "vendor/stringline-0.1.0-py3-none-any.whl"',
                      self.make("-n", "install-stringline", env=env).stdout)
        self.assertEqual(self.make("-n", env=env).stdout, self.make("-n", "check", env=env).stdout)
        result = self.make(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("generated files are current\n"), result.stdout)
        # Each target check runs is phony, also where estate.mk forgets it and a directory takes the target's name.
        (self.estate / "estate.mk").write_text("ESTATE_CHECKS := generated\ngenerated: ; @echo generated files are current\n")
        (self.estate / "generated").mkdir()
        self.assertIn("echo generated files are current", self.make("-n", "check", env=env).stdout)
        (self.estate / "generated").rmdir()
        # A failing estate check fails make check.
        (self.estate / "estate.mk").write_text(
            "ESTATE_CHECKS := generated\n.PHONY: generated\ngenerated: ; @echo generated files are stale >&2; exit 1\n")
        result = self.make("check", env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("generated files are stale", result.stderr)

    def test_the_pin_must_name_this_release_quoted(self):
        major, minor = PIN.split(".")
        other = f"{major}.{int(minor) + 1}"
        original = (self.estate / "stringline.yaml").read_text()
        for line, message in (
                ("", f'stringline.yaml: missing stringline: "{PIN}"'),
                (f'stringline: "{other}"', f'stringline.yaml pins Stringline "{other}", but this is Stringline {stringline.__version__}'),
                (f'stringline: "{PIN}.0"', f'stringline.yaml: Expected stringline: "{PIN}" (major.minor).\n'),
                (f"stringline: {PIN}", f'quote the stringline pin, e.g. stringline: "{PIN}"')):
            with self.subTest(line):
                (self.estate / "stringline.yaml").write_text(original)
                self.pin(line)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertNotIn(f'"{PIN}.0"', result.stderr)

    def test_duplicate_manifest_keys_fail(self):
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_text()
        # At any depth.
        # At the repeat, by line and column, without the key.
        for before, after, marker, rule in (
                (f'stringline: "{PIN}"', f'stringline: "{PIN}"\nstringline: "{PIN}"', "stringline:", "duplicate key"),
                ("external: {}", "external: {a: [{b: 1, b: 2}]}", "b: 2", "duplicate key"),
                # Two spellings of one value are one key too.
                (f'stringline: "{PIN}"', f'stringline: "{PIN}"\nverify: [{{yes: 0, true: 1}}]', "true: 1",
                 "one key spelled two ways"),
                (f'stringline: "{PIN}"', f'stringline: "{PIN}"\nverify: {{1: a, 0x1: b}}', "0x1: b", "one key spelled two ways")):
            with self.subTest(after):
                manifest.write_text(original.replace(before, after))
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"SL-MAN-001 stringline.yaml: invalid YAML at {place(manifest.read_text(), marker)}: {rule}\n",
                              result.stderr)

    def test_manifest_merge_keys_fail(self):
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_text()
        # Two pins behind a merge key, and a merge key on a nested mapping.
        for before, after in ((f'stringline: "{PIN}"', f'<<: {{stringline: "{PIN}", stringline: "{PIN}"}}'),
                              ("external: {}", "external: {<<: {}}")):
            with self.subTest(after):
                manifest.write_text(original.replace(before, after))
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn("stringline.yaml: merge keys (<<) are not supported", result.stderr)
        # The walk over nested mappings ends on an alias cycle.
        manifest.write_text(original.replace("external: {}", "external: &loop {self: *loop}"))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("stringline.yaml: keep external: {}; an estate cannot reference another estate", result.stderr)

    def test_manifest_failures_name_the_manifest(self):
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_bytes()
        line = original.count(b"\n") + 1
        cases = [
            (original + b"date: 2026-02-31\n", f"invalid YAML at line {line}, column 7: cannot read the value as !!timestamp"),
            (original + b'note: "a\x00"\n', f"invalid YAML at position {len(original) + 8}: unacceptable character #x0000: "
                                             "special characters are not allowed"),
            (b"\xff\xfe\x00bad", "not UTF-8 text"),
        ]
        for text, message in cases:
            with self.subTest(message):
                manifest.write_bytes(text)
                result = self.check("--json")
                self.assertEqual((result.returncode, result.stderr), (1, ""))
                self.assertEqual([d for d in json.loads(result.stdout) if d["severity"] == "error"], [
                    {"file": "stringline.yaml", "path": None, "code": "SL-MAN-001", "severity": "error", "message": message}])

    def test_tagged_values_in_any_file_are_yaml_errors(self):
        self.example()
        # PyYAML's own constructors fail on such a value; it is reported where it stands, as in the manifest.
        names = ("org/catalog-info.yaml", "context/commerce/order.md", "contracts/commerce/orders.odcs.yaml",
                 "events/commerce/order.placed.v1.schema.yaml", "sinks/segment_spec.yaml")
        for name in names:
            path = self.estate / name
            text = path.read_text()
            path.write_text(text.replace("---\n", "---\nx: !!bool maybe\n", 1) if name.endswith(".md") else
                            f"{text}x: !!bool maybe\n")
        errors = self.errors(self.check())
        for name in names:
            with self.subTest(name):
                self.assertTrue(any(re.fullmatch(rf"{re.escape(name)}: invalid YAML at line \d+, column 4: "
                                                 r"cannot read the value as !!bool", error) for error in errors), errors)
        self.assertNotIn("maybe", "\n".join(errors))
        # Others raise ValueError, as !!int does on text; a shared schema is reported once, where it stands.
        self.example()
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "x: !!int text\n")
        self.assertEqual(self.errors(self.check()), [
            f"events/_shared.schema.yaml: invalid YAML at line {shared.read_text().count(chr(10))}, column 4: "
            "cannot read the value as !!int"])

    def test_tagged_manifest_values_are_manifest_errors(self):
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_text()
        line = original.count("\n") + 1
        for value, tag in (("!!int", "!!int"), ("!!bool maybe", "!!bool"), ("!!timestamp nope", "!!timestamp")):
            manifest.write_text(f"{original}verbs: {value}\n")
            error = {"file": "stringline.yaml", "path": None, "code": "SL-MAN-001", "severity": "error",
                     "message": f"invalid YAML at line {line}, column 8: cannot read the value as {tag}"}
            for command in ("check --json", "index"):
                with self.subTest(value=value, command=command):
                    result = cli(*command.split(), "--root", str(self.estate), cwd=self.tmp)
                    # index also prints its diagnostics on stderr; check --json prints them only as JSON.
                    self.assertEqual(result.returncode, 1, result.stderr)
                    output = json.loads(result.stdout)
                    diagnostics = output if command == "check --json" else output["diagnostics"]
                    if command == "check --json":
                        self.assertEqual(result.stderr, "")
                    self.assertEqual([d for d in diagnostics if d["severity"] == "error"], [error])

    def test_declarations_need_org(self):
        # An org catalog, a sink profile alone, an API definition alone.
        for name in ("org/catalog-info.yaml", "sinks/posthog.yaml", "services/commerce.checkout/openapi.yaml"):
            with self.subTest(name):
                (self.estate / name).parent.mkdir(exist_ok=True)
                shutil.copy(EXAMPLE / name, self.estate / name)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn("stringline.yaml: org must be the GitHub organization handle, lowercase, matching "
                              "[a-z0-9](?:-?[a-z0-9])* and at most 39 characters, e.g. org: acme (got '')", result.stderr)
                (self.estate / name).unlink()

    def test_every_check_skips_dotfiles(self):
        # One file set for the org check, the index, the validators and the history diffs.
        (self.estate / "policies").mkdir(exist_ok=True)
        (self.estate / "policies/.commerce.cedar").write_text('@id("commerce.read")\npermit (principal, action, resource);\n')
        drafts = {"services/.draft": "services/commerce.checkout", "contracts/.draft": "contracts/commerce",
                  "events/.draft": "events/commerce"}
        for draft, source in drafts.items():
            shutil.copytree(EXAMPLE / source, self.estate / draft)
        commit(self.estate)
        for draft in ("contracts/.draft", "events/.draft"):  # a removed draft is no removed contract or event
            shutil.rmtree(self.estate / draft)
        (self.estate / "services/.draft/openapi.yaml").unlink()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check: 0 definitions", result.stdout)
        result = cli("index", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual(json.loads(result.stdout), {"definitions": {}, "diagnostics": []}, result.stderr)
        result = self.make("check", "VACUUM=false", "OASDIFF=false", "DATACONTRACT=false")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_org_is_required_and_well_formed(self):
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_text()
        for line, got in (("", "None"), ("org: Wrong", "'Wrong'"), ("org: acme_labs", "'acme_labs'"),
                          ("org: -acme", "'-acme'"), ("org: acme--labs", "'acme--labs'"), (f"org: {'a' * 40}", f"'{'a' * 40}'")):
            with self.subTest(line):
                manifest.write_text(original.replace('org: ""', line))
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"e.g. org: acme (got {got})", result.stderr)

    def test_conventions_follow_org(self):
        self.example()
        for path in self.estate.rglob("*"):
            if path.is_file():
                path.write_text(path.read_text().replace("acme", "example").replace("Acme", "Example"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("check: 16 definitions", result.stdout)
        result = cli("index", "--cedar", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"type": "Example::Group"', result.stdout)

    def test_hyphenated_orgs_derive_one_token(self):
        # The handle names GitHub owners, the OKF key and CloudEvents types; Ossie and Cedar take the token.
        for handle, vendor, namespace in (("acme-labs", "acme_labs", "Acme_labs"), ("3-acme", "_3_acme", "_3_acme")):
            with self.subTest(handle):
                self.example()
                edits = {"stringline.yaml": [("org: acme", f"org: {handle}")],
                         "CODEOWNERS": [("@acme/", f"@{handle}/")],
                         "semantic/commerce.ontology.yaml": [("x-acme-owner", f"x-{handle}-owner")],
                         "events/fixtures/commerce/order.placed.v1/placed.cloudevent.json": [("com.acme.", f"com.{handle}.")],
                         "semantic/commerce.ossie.yaml": [("vendor_name: acme", f"vendor_name: {vendor}")],
                         "policies/commerce.cedar": [("Acme::", f"{namespace}::")],
                         "policies/schema.cedarschema": [("namespace Acme", f"namespace {namespace}")]}
                for name, pairs in edits.items():
                    path = self.estate / name
                    text = path.read_text()
                    for old, new in pairs:
                        self.assertIn(old, text, name)
                        text = text.replace(old, new)
                    path.write_text(text)
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
                result = cli("index", "--cedar", "--root", str(self.estate), cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'"type": "{namespace}::Group"', result.stdout)
                # The extension under the token is the estate's own, so its references are checked.
                ossie = self.estate / "semantic/commerce.ossie.yaml"
                ossie.write_text(ossie.read_text().replace('concept: "concept:commerce/order"', 'concept: "concept:commerce/gone"'))
                self.assertIn(".data.concept: dangling reference concept:commerce/gone", self.check().stderr)

    def test_a_context_page_needs_a_body_or_a_description(self):
        self.example()
        page = self.estate / "context/commerce/order.md"
        for description, body, status in (("", "  \t", 1), ('description: "  "', "", 1), ("description: 123", "", 1),
                                          ("description: A confirmed purchase.", "", 0), ("", "A confirmed purchase.", 0)):
            with self.subTest(description=description, body=body):
                page.write_text(f"---\ntype: Concept\n{description}\n---\n{body}\n")
                result = self.check()
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stderr.count("SL-CTX-004"), status, result.stderr)

    def test_footnotes_are_not_link_targets(self):
        self.example()
        page = self.estate / "context/commerce/order.md"
        page.write_text(page.read_text() + """
Kept.[^policy] See also [^file] and [^title].

[^policy]: Handbook
[^file]: refund-policy.pdf
[^title]: Policy "Returns"
""")
        result = self.check()
        self.assertNotIn("SL-CTX-005", result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_unavailable_link_target_does_not_hide_later_findings(self):
        self.example()
        page = self.estate / "context/commerce/order.md"
        folder = page.parent / "private"
        folder.mkdir()
        (folder / "prices.md").touch()
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        page.write_text("---\ntype: Concept\nx-acme-owner: group:default/absent\n---\n"
                        f"[prices](private/prices.md) [terms]({'a' * 512}.md) [refunds](refund%20rules.md)\n")
        result = self.check()
        self.assertNotIn("SL-READ-004", result.stderr)
        self.assertIn("SL-REF-004", result.stderr)
        self.assertIn("warning: SL-CTX-005 context/commerce/order.md: missing link target refund rules.md", result.stderr)

    def test_context_links_are_relative_to_the_page(self):
        self.example()
        page = self.estate / "context/commerce/order.md"
        (self.tmp / "price list.md").write_text("Prices\n")
        page.write_text(page.read_text() + """
[Definition](#definition) [Shop](https://shop.example/cart) [Site](//shop.example)
[Contact](mailto:team@example.com) [Order](./order.md?view=full#rules)
[Prices](../../../price%20list.md#euros) [Prices](<../../../price list.md> "EUR")
`[sample](not-a-link.md)`

~~~
[sample](not-a-link.md)
~~~
""")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("SL-CTX-005", result.stderr)
        page.write_text(page.read_text() + "[Margin](margin.md#gross) and [refunds][r].\n\n[r]: ../refunds.md\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("SL-CTX-005"), 2, result.stderr)
        for target in ("margin.md", "../refunds.md"):
            self.assertIn(f"warning: SL-CTX-005 context/commerce/order.md: missing link target {target}", result.stderr)

    def test_ontology_concepts_pages_owners_and_stubs(self):
        self.example()
        path = self.estate / "semantic/commerce.ontology.yaml"
        ontology = yaml.safe_load(path.read_text())
        ontology["concepts"] += [
            {"name": "OrderLineItem", "type": "EntityType", "annotations": {"x-acme-owner": "group:default/analytics"}},
            {"name": "Customer", "type": "EntityType", "annotations": {"x-acme-concept": "concept:crm/customer"}},
            {"name": "Integer", "type": "ValueType"}]
        path.write_text(yaml.safe_dump(ontology))
        page = self.estate / "context/crm/customer.md"
        page.parent.mkdir()
        page.write_text("---\ntype: Business Concept\nx-acme-owner: group:default/commerce\n---\nA buyer.\n")
        page = self.estate / "context/commerce/order_line_item.md"
        page.write_text("---\ntype: Business Concept\nx-acme-owner: group:default/analytics\n---\nAn item in an order.\n")
        with contextlib.chdir(self.estate):
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertEqual([str(d) for d in findings if d.severity == "error"], [])
        self.assertEqual(index["concept:commerce/order"]["definitions"],
                         ["semantic/commerce.ontology.yaml", "context/commerce/order.md"])
        self.assertIn("concept:commerce/order_number", index)
        self.assertIn("concept:commerce/order_line_item", index)
        self.assertNotIn("concept:commerce/customer", index)
        self.assertNotIn("concept:commerce/integer", index)
        self.assertIn("semantic/commerce.ontology.yaml:concepts[5].annotations.x-acme-concept",
                      index["concept:crm/customer"]["referenced_by"])

    def test_stub_name_matches_the_pascal_case_of_a_page_id(self):
        self.example()
        ontology = self.estate / "semantic/commerce.ontology.yaml"
        original = ontology.read_text()
        pages = self.estate / "context/tax"
        pages.mkdir()
        for slug, name in (("form_1099", "Form1099"), ("tax.return_line", "TaxReturnLine")):
            with self.subTest(slug=slug):
                (pages / f"{slug}.md").write_text(f"---\ntype: Business Concept\nx-acme-owner: group:default/commerce\n---\n{name}\n")
                ontology.write_text(original + f"  - name: {name}\n    type: EntityType\n"
                                    f"    annotations: {{x-acme-concept: concept:tax/{slug}}}\n")
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_customer_owned_in_another_namespace(self):
        self.example()
        semantic = self.estate / "semantic"
        page = self.estate / "context/crm/customer.md"
        page.parent.mkdir()
        page.write_text("---\ntype: Business Concept\ntitle: Customer\n---\nA buyer.\n")
        customer = {"name": "Customer", "type": "EntityType", "identify_by": ["id"], "relationships": [
            {"name": "id", "roles": [{"concept": "String"}], "multiplicity": "OneToOne",
             "verbalizes": ["{Customer} has identifier {String}"]}]}
        crm = {"version": "0.3.0.dev0", "name": "crm", "annotations": {"x-acme-owner": "group:default/analytics"},
               "concepts": [customer]}
        owner = semantic / "crm.ontology.yaml"
        owner.write_text(yaml.safe_dump(crm))
        ontology = semantic / "commerce.ontology.yaml"
        order = yaml.safe_load(ontology.read_text())
        order["concepts"][-1]["relationships"].append({
            "name": "buyer", "roles": [{"concept": "Customer"}], "multiplicity": "ManyToOne",
            "verbalizes": ["{Order} was placed by {Customer}"]})
        order["concepts"].append(customer | {"annotations": {"x-acme-concept": "concept:crm/customer"}})
        ontology.write_text(yaml.safe_dump(order))
        model = semantic / "commerce.ossie.yaml"
        model.write_text(model.read_text().replace("      - {name: status", "      - {name: buyer_id, expression: "
                                                   "{sql: buyer_id}, datatype: String}\n      - {name: status"))
        mapping = semantic / "commerce.mapping.yaml"
        mapping.write_text(mapping.read_text() + "          - {relationship: buyer, object_mapping: "
                           "{concept: Customer, expression: orders.buyer_id}}\n")

        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.make("check", "VACUUM=true", "CEDAR=true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with contextlib.chdir(self.estate):
            _, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertNotIn("concept:commerce/customer", index)
        self.assertEqual(index["concept:crm/customer"], {
            "definitions": ["semantic/crm.ontology.yaml", "context/crm/customer.md"],
            "referenced_by": ["semantic/commerce.ontology.yaml:concepts[4].annotations.x-acme-concept"]})

        for file, before, after, run, message in (
                (owner, "name: Customer", "name: Client", self.check, "dangling reference concept:crm/customer"),
                (page, "title: Customer", "x-acme-owner: group:default/commerce", self.check, "page owner differs"),
                (ontology, "concept:crm/customer", "concept:commerce/customer", self.check, "another namespace"),
                (ontology, "concept:crm/customer", "concept:crm/buyer", self.check, "same concept"),
                (mapping, "relationship: buyer", "relationship: seller", lambda: self.make("check", "VACUUM=true", "CEDAR=true"), "seller"),
                (mapping, "orders.buyer_id", "orders.client_id", lambda: self.make("check", "VACUUM=true", "CEDAR=true"), "orders.client_id")):
            with self.subTest(file=file.name, after=after):
                original = file.read_text()
                file.write_text(original.replace(before, after))
                result = run()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr + result.stdout)
                file.write_text(original)

    def test_ontology_diagnostics(self):
        self.example()
        path = self.estate / "semantic/commerce.ontology.yaml"
        original = yaml.safe_load(path.read_text())
        for code, field, patch in (
                ("SL-ONT-001", "name", {"name": "elsewhere"}),
                ("SL-ONT-002", "annotations.x-acme-owner", {"annotations": {}}),
                ("SL-REF-004", "annotations.x-acme-owner", {"annotations": {"x-acme-owner": "group:default/missing"}}),
                ("SL-ONT-003", "concepts[0].name", {"concepts": [{"name": "SKUCode"}]}),
                ("SL-ONT-003", "concepts[0].name", {"concepts": [{"name": "A" + "b" * 63}]}),
                ("SL-REF-004", "concepts[0].annotations.x-acme-concept",
                 {"concepts": [{"name": "Customer", "annotations": {"x-acme-concept": "concept:crm/customer"}}]}),
                ("SL-ONT-005", "concepts[0].annotations.x-acme-concept",
                 {"concepts": [{"name": "Order", "annotations": {"x-acme-concept": "concept:commerce/order"}}]}),
                ("SL-ONT-005", "concepts[0].annotations.x-acme-concept",
                 {"concepts": [{"name": "Customer", "annotations": {"x-acme-concept": "concept:crm/account"}}]})):
            with self.subTest(patch=patch), contextlib.chdir(self.estate):
                path.write_text(yaml.safe_dump(original | patch))
                findings, *_ = check(checker.Estate(Path.cwd()), None)
                self.assertIn((code, field), [(d.code, d.path) for d in findings if d.file == "semantic/" + path.name])
                if "SKUCode" in path.read_text():
                    self.assertIn("SkuCode", " ".join(d.message for d in findings))
        path.write_text(yaml.safe_dump(original))
        page = self.estate / "context/commerce/order.md"
        page.write_text("---\ntype: Business Concept\nx-acme-owner: group:default/analytics\n---\nA confirmed purchase.\n")
        self.assertIn("SL-ONT-004", self.check().stderr)
        path.write_text(yaml.safe_dump(original | {"concepts": []}))
        result = self.check().stderr
        self.assertIn("SL-ONT-004 context/commerce/order.md", result)
        self.assertIn("x-event.concept: dangling reference concept:commerce/order", result)
        self.assertIn("contracts/commerce/orders.odcs.yaml:description.authoritativeDefinitions[0].url: "
                      "dangling reference concept:commerce/order", result)
        path.rename(path.with_name("bad_ns.ontology.yaml"))
        self.assertIn("SL-ONT-001 semantic/bad_ns.ontology.yaml", self.check().stderr)

    def test_ontology_edge_cases(self):
        self.example()
        path = self.estate / "semantic/commerce.ontology.yaml"
        original = yaml.safe_load(path.read_text())
        # Names whose capitalized segments would not round-trip (e.g. A_B -> AB) must not suggest an invalid name.
        for bad in ("A_B", "Order_A_B", "UserI_D", "I_O_Error"):
            with self.subTest(bad=bad), contextlib.chdir(self.estate):
                path.write_text(yaml.safe_dump(original | {"concepts": [{"name": bad}]}))
                findings, *_ = check(checker.Estate(Path.cwd()), None)
                matches = [d for d in findings if d.code == "SL-ONT-003" and d.path == "concepts[0].name"]
                self.assertEqual(len(matches), 1)
                self.assertNotIn("; use ", matches[0].message)
        # An overlong stub target is already SL-REF-002 and must not also emit a spurious SL-ONT-005.
        with self.subTest("overlong stub"), contextlib.chdir(self.estate):
            path.write_text(yaml.safe_dump(original | {"concepts": [
                {"name": "Customer", "annotations": {"x-acme-concept": "concept:crm/" + "a" * 64}}]}))
            findings, *_ = check(checker.Estate(Path.cwd()), None)
            codes = [d.code for d in findings if d.file == "semantic/commerce.ontology.yaml"
                     and d.path == "concepts[0].annotations.x-acme-concept"]
            self.assertEqual(codes, ["SL-REF-002"])
        # When the ontology lacks its default owner (SL-ONT-002), a page with an owner does not get a spurious SL-ONT-004.
        with self.subTest("missing ontology owner"), contextlib.chdir(self.estate):
            path.write_text(yaml.safe_dump(original | {"annotations": {}}))
            page = self.estate / "context/commerce/order.md"
            page.write_text("---\ntype: Business Concept\nx-acme-owner: group:default/commerce\n---\nA confirmed purchase.\n")
            findings, *_ = check(checker.Estate(Path.cwd()), None)
            self.assertIn(("SL-ONT-002", "semantic/commerce.ontology.yaml"), [(d.code, d.file) for d in findings])
            self.assertNotIn(("SL-ONT-004", "context/commerce/order.md"), [(d.code, d.file) for d in findings])
        # Without an ontology in a namespace, pages define concepts and require x-<org>-owner just as before.
        with self.subTest("page without ontology"), contextlib.chdir(self.estate):
            page = self.estate / "context/crm/customer.md"
            page.parent.mkdir()
            page.write_text("---\ntype: Business Concept\ntitle: Customer\n---\nA buyer.\n")
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
            self.assertIn("concept:crm/customer", index)
            self.assertIn(("SL-REF-002", "context/crm/customer.md", "x-acme-owner"),
                          [(d.code, d.file, d.path) for d in findings])

    def test_check_summary_points_to_ossie_rules(self):
        hint = "stringline check --full checks Ossie's rules"
        self.assertNotIn(hint, self.check().stdout)
        self.example()
        for has_mapping in (True, False):
            with self.subTest(has_mapping=has_mapping):
                if not has_mapping:
                    (self.estate / "semantic/commerce.mapping.yaml").unlink()
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.rstrip().endswith(hint), result.stdout)

    def test_mapping_requires_both_named_siblings(self):
        self.example()
        path = self.estate / "semantic/commerce.mapping.yaml"
        original = yaml.safe_load(path.read_text())
        for field, value in (("name", "other"), ("ontology_ref", {"name": "other", "iri": "./commerce.ontology.yaml"}),
                             ("semantic_model_ref", {"name": "commerce", "iri": "../other.yaml"})):
            with self.subTest(field=field):
                path.write_text(yaml.safe_dump(original | {field: value}))
                self.assertIn(f"SL-ONT-006 semantic/{path.name}:{field}", self.check().stderr)
        path.write_text(yaml.safe_dump(original))
        for suffix in ("ontology", "ossie"):
            with self.subTest(suffix=suffix):
                sibling = path.with_name(f"commerce.{suffix}.yaml")
                away = sibling.rename(self.tmp / sibling.name)
                self.assertIn("SL-ONT-006", self.check().stderr)
                away.rename(sibling)
        path.rename(path.with_name("bad_ns.mapping.yaml"))
        self.assertIn("SL-ONT-006 semantic/bad_ns.mapping.yaml", self.check().stderr)

    def test_unreadable_ontology_keeps_pages_from_defining_concepts(self):
        self.example()
        path = self.estate / "semantic/commerce.ontology.yaml"
        path.rename(self.tmp / path.name)
        path.symlink_to("missing")
        with contextlib.chdir(self.estate):
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertNotIn("concept:commerce/order", index)
        self.assertIn(("SL-READ-004", "semantic/commerce.ontology.yaml"), [(d.code, d.file) for d in findings])
        self.assertIn(("SL-ONT-004", "context/commerce/order.md"), [(d.code, d.file) for d in findings])

    def test_stub_page_and_duplicate_ontology_declaration(self):
        self.example()
        path = self.estate / "semantic/commerce.ontology.yaml"
        ontology = yaml.safe_load(path.read_text())
        ontology["concepts"] += [ontology["concepts"][0], {"name": "Customer", "type": "EntityType",
                                  "annotations": {"x-acme-concept": "concept:crm/customer"}}]
        path.write_text(yaml.safe_dump(ontology))
        page = self.estate / "context/commerce/customer.md"
        page.write_text("---\ntype: Business Concept\ntitle: Customer\n---\nA buyer.\n")
        with contextlib.chdir(self.estate):
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertNotIn("concept:commerce/customer", index)
        self.assertIn(("SL-ONT-004", "context/commerce/customer.md"), [(d.code, d.file) for d in findings])
        self.assertIn(("SL-REF-005", "semantic/commerce.ontology.yaml"), [(d.code, d.file) for d in findings])

    def test_semantic_mapping_rejects_a_renamed_model_field(self):
        self.example()
        model = self.estate / "semantic/commerce.ossie.yaml"
        model.write_text(model.read_text().replace("net_minor", "net_cents"))
        result = self.make("check", "VACUUM=true", "CEDAR=true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("orders.net_minor", result.stderr)

    def test_checker_confines_semantic_files_and_directory(self):
        self.example()
        for kind in ("ontology", "mapping", "ossie"):
            with self.subTest(kind=kind):
                path = self.estate / f"semantic/commerce.{kind}.yaml"
                outside = path.rename(self.tmp / path.name)
                path.symlink_to(outside)
                result = self.check()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"SL-READ-004 semantic/commerce.{kind}.yaml: resolves outside the estate", result.stderr)
                path.unlink()
                outside.rename(path)
        # A standalone Ossie model (without ontology or mapping) is confined the same way.
        (self.estate / "semantic/commerce.ontology.yaml").unlink()
        (self.estate / "semantic/commerce.mapping.yaml").unlink()
        page = self.estate / "context/commerce/order.md"
        page.write_text(page.read_text().replace("status: draft", "status: draft\nx-acme-owner: group:default/commerce"))
        ossie = self.estate / "semantic/commerce.ossie.yaml"
        outside = ossie.rename(self.tmp / ossie.name)
        ossie.symlink_to(outside)
        result = self.check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SL-READ-004 semantic/commerce.ossie.yaml: resolves outside the estate", result.stderr)
        # A symlinked semantic/ directory pointing outside the estate fails closed in both core and full checks.
        outside_dir = self.tmp / "outside_semantic"
        outside_dir.mkdir()
        semantic = self.estate / "semantic"
        semantic.rename(self.tmp / "old_semantic")
        semantic.symlink_to(outside_dir)
        with contextlib.chdir(self.estate):
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertNotIn("concept:commerce/order", index)
        self.assertIn(("SL-READ-004", "semantic"), [(d.code, d.file) for d in findings])
        result = self.make("check", "VACUUM=true", "CEDAR=true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("resolves outside the estate", result.stderr)

    def test_semantic_cannot_skip_an_unreadable_directory(self):
        self.example()
        directory = self.estate / "semantic"
        directory.chmod(0)
        try:
            if os.access(directory, os.R_OK):
                self.skipTest("current user can read directories without permission bits")
            result = self.make("check", "VACUUM=true", "CEDAR=true")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SL-READ-004 semantic:", result.stderr)
        finally:
            directory.chmod(0o755)

    def test_unknown_ontology_namespace_still_checks_context_pages(self):
        self.example()
        semantic = self.estate / "semantic"
        semantic.rename(self.tmp / "unavailable")
        semantic.symlink_to("missing")
        page = self.estate / "context/commerce/order.md"
        page.write_text("missing frontmatter")
        with contextlib.chdir(self.estate):
            self.assertEqual(checker.visible(Path.cwd(), "semantic/*.ontology.yaml"), [])
            findings, index, *_ = check(checker.Estate(Path.cwd()), None)
        self.assertNotIn("concept:commerce/order", index)
        codes = [(d.code, d.file) for d in findings]
        self.assertIn(("SL-READ-004", "semantic"), codes)
        self.assertIn(("SL-CTX-001", "context/commerce/order.md"), codes)

    def test_semantic_validates_ontology_and_mapping_offline(self):
        # Empty semantic/ skips the step without invoking any tool.
        (self.estate / "semantic").mkdir(exist_ok=True)
        self.assertEqual(self.make("check", "OSSIE=false").returncode, 0)
        self.example()
        offline = {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
                   "ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}
        result = self.make("check", "VACUUM=true", "CEDAR=true", env=offline)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("ossie: passed", result.stdout)
        self.assertNotIn("ok -- validation done", result.stdout)
        # Cross-file $ref in ontology.json (AIContext in ossie-schema.json) fails offline.
        ontology = self.estate / "semantic/commerce.ontology.yaml"
        original_ontology = ontology.read_text()
        ontology.write_text(original_ontology + "ai_context: 123\n")
        result = self.make("check", "VACUUM=true", "CEDAR=true", env=offline)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[Schema] ai_context:", result.stderr)
        ontology.write_text(original_ontology)
        # Cross-file $ref in mapping.json (ConceptMapping in ontology.json) fails offline.
        mapping = self.estate / "semantic/commerce.mapping.yaml"
        mapping.write_text(mapping.read_text().replace("  - concept: Order", "  - bad_key: 1"))
        result = self.make("check", "VACUUM=true", "CEDAR=true", env=offline)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[Schema] concept_mappings -> 0:", result.stderr)
        # Ontology-only semantic/ runs validate.py directly.
        mapping.unlink()
        (self.estate / "semantic/commerce.ossie.yaml").unlink()
        result = self.make("check", "VACUUM=true", "CEDAR=true", env=offline)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("ossie: passed", result.stdout)

    def test_ossie_indexes_dataset_metrics_and_foreign_datasets(self):
        self.example()
        model = self.estate / "semantic/finance.ossie.yaml"
        model.write_text(
            "version: 0.3.0.dev0\nname: finance\ndatasets:\n"
            "  - name: orders\n    source: {kind: table, identifier: [warehouse, commerce, orders]}\n"
            "    nonportable_extensions:\n      - vendor_name: acme\n        data: {dataset: \"dataset:commerce/orders\"}\n"
            "    metrics:\n      - name: order_count\n        expression: {sql: COUNT(*)}\n"
            "        nonportable_extensions:\n          - vendor_name: acme\n"
            "            data: {concept: \"concept:commerce/order\", owner: \"group:default/commerce\"}\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        index = json.loads(cli("index", "--root", str(self.estate), cwd=self.tmp).stdout)["definitions"]
        self.assertEqual(index["metric:finance/orders.order_count"]["definitions"], ["semantic/finance.ossie.yaml"])
        self.assertIn("semantic/finance.ossie.yaml:datasets[0].nonportable_extensions[0].data.dataset",
                      index["dataset:commerce/orders"]["referenced_by"])
        # Every dataset extension is checked: a dangling one fails beside a valid one.
        original = model.read_text()
        model.write_text(original.replace(
            "    nonportable_extensions:\n      - vendor_name: acme\n",
            "    nonportable_extensions:\n      - vendor_name: acme\n        data: {dataset: \"dataset:finance/typo\"}\n"
            "      - vendor_name: acme\n", 1))
        self.assertEqual(self.errors(self.check()), [
            "semantic/finance.ossie.yaml:datasets[0].nonportable_extensions[0].data.dataset: "
            "dangling reference dataset:finance/typo"])
        # A dataset metric's extension is checked like a model metric's.
        model.write_text(original.replace("concept:commerce/order", "concept:commerce/gone"))
        self.assertEqual(self.errors(self.check()), [
            "semantic/finance.ossie.yaml:datasets[0].metrics[0].nonportable_extensions[0].data.concept: "
            "dangling reference concept:commerce/gone"])

    def test_backstage_relations_are_typed_references(self):
        self.example()
        service = self.estate / "services/commerce.checkout/catalog-info.yaml"
        original = service.read_text()
        relations = ("  providesApis: [api:commerce/checkout]\n  consumesApis: [api:commerce/checkout]\n"
                     "  dependsOn: [component:commerce/checkout]\n")
        service.write_text(original.replace("  providesApis: [api:commerce/checkout]\n", relations, 1))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        cases = [
            ("providesApis: [api:commerce/checkout]", "providesApis: [api:commerce/gone]",
             "services/commerce.checkout/catalog-info.yaml:doc[1].spec.providesApis[0]: dangling reference api:commerce/gone"),
            ("consumesApis: [api:commerce/checkout]", "consumesApis: [api:commerce/gone]",
             "services/commerce.checkout/catalog-info.yaml:doc[1].spec.consumesApis[0]: dangling reference api:commerce/gone"),
            ("dependsOn: [component:commerce/checkout]", "dependsOn: [resource:commerce/gone]",
             "services/commerce.checkout/catalog-info.yaml:doc[1].spec.dependsOn[0]: dangling reference resource:commerce/gone"),
            ("dependsOn: [component:commerce/checkout]", "dependsOn: [api:commerce/checkout]",
             "services/commerce.checkout/catalog-info.yaml:doc[1].spec.dependsOn[0]: expected component or resource, "
             "got api (api:commerce/checkout)"),
            ("consumesApis: [api:commerce/checkout]", "consumesApis: [checkout]",
             "services/commerce.checkout/catalog-info.yaml:doc[1].spec.consumesApis[0]: invalid reference; expected a "
             "<kind>:<namespace>/<name> ID of kind api"),
        ]
        for old, new, message in cases:
            with self.subTest(message):
                service.write_text(original.replace("  providesApis: [api:commerce/checkout]\n", relations, 1).replace(old, new))
                self.assertEqual(self.errors(self.check()), [message])

    def test_event_entities_may_have_dots(self):
        self.example()
        source = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        events = self.estate / "events/commerce"
        (events / "order.line.added.v1.schema.yaml").write_text(
            source.replace("order.placed", "order.line.added"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        index = json.loads(cli("index", "--root", str(self.estate), cwd=self.tmp).stdout)["definitions"]
        self.assertEqual(index["event:commerce/order.line.added"]["definitions"], ["events/commerce/order.line.added.v1.schema.yaml"])
        # The action is the last segment, and the title keeps its 63-character limit.
        (events / "order.line.added.v1.schema.yaml").unlink()
        long = "order." + "line." * 12 + "added"
        (events / f"{long}.v1.schema.yaml").write_text(source.replace("order.placed", long))
        self.assertIn(f"events/commerce/{long}.v1.schema.yaml: event name exceeds 63 characters or has an invalid namespace",
                      self.errors(self.check()))
        (events / f"{long}.v1.schema.yaml").unlink()
        (events / "placed.v1.schema.yaml").write_text(source.replace("order.placed", "placed"))
        self.assertIn("events/commerce/placed.v1.schema.yaml: expected <entity>.<action>.v<major>.schema.yaml",
                      self.errors(self.check()))

    def test_estates_extend_the_verb_list(self):
        self.example()
        source = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        (self.estate / "events/commerce/order.line.clicked.v1.schema.yaml").write_text(source.replace("order.placed", "order.line.clicked"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: SL-EVT-006 events/commerce/order.line.clicked.v1.schema.yaml: unknown past-tense verb in order.line.clicked; "
                      "if clicked is one, add it to verbs in stringline.yaml", result.stderr)
        manifest = self.estate / "stringline.yaml"
        original = manifest.read_text()
        manifest.write_text(original + "verbs: [clicked]\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("warning:", result.stderr)
        manifest.write_text(original + "verbs: [Clicked]\n")
        self.assertEqual(self.errors(self.check()), [
            "stringline.yaml: verbs must be a list of snake_case past-tense verbs, e.g. verbs: [clicked] (got ['Clicked'])"])

    def test_shared_schemas_may_be_modular(self):
        self.example()
        shared = self.estate / "events/_shared"
        shared.mkdir()
        (shared / "money.schema.yaml").write_text(
            "$schema: https://json-schema.org/draft/2020-12/schema\n$defs:\n  minor: {$ref: '../_shared.schema.yaml#/$defs/money_minor'}\n")
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        original = event.read_text()
        modular = original.replace("tax_minor: {$ref: ../_shared.schema.yaml#/$defs/money_minor}",
                                   "tax_minor: {$ref: ../_shared/money.schema.yaml#/$defs/minor}")
        self.assertNotEqual(modular, original)
        event.write_text(modular)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # The shared definition still applies: a negative amount in a fixture fails.
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        payload = fixture.read_text()
        fixture.write_text(payload.replace('"tax_minor": 420', '"tax_minor": -1'))
        self.assertIn("events/fixtures/commerce/order.placed.v1/basic.json: $.tax_minor: fails minimum: 0",
                      self.errors(self.check()))
        fixture.write_text(payload)
        # A shared schema may also be referenced whole.
        (shared / "ids.schema.yaml").write_text("anyOf: [{type: number}, {type: string}]\n")
        event.write_text(modular.replace("../_shared/money.schema.yaml#/$defs/minor", "../_shared/ids.schema.yaml"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # A bad $ref names the file, the place and the target, without a traceback.
        at = "events/commerce/order.placed.v1.schema.yaml: /properties/tax_minor/$ref"
        cases = [
            ("../_shared/missing.schema.yaml#/$defs/minor",
             f"{at}: $ref ../_shared/missing.schema.yaml#/$defs/minor: no file at events/_shared/missing.schema.yaml"),
            ("../_shared/money.schema.yaml#/$defs/major",
             f"{at}: $ref ../_shared/money.schema.yaml#/$defs/major: events/_shared/money.schema.yaml has nothing at /$defs/major"),
            *((target, f"{at}: $ref {target} {UNSUPPORTED}") for target in (
                "../../../outside.schema.yaml", "../../sinks/schemas/segment_spec.order_completed.schema.yaml",
                "https://example.invalid/money.json", "../_shared/money.schema.yaml#minor",
                # Any pointer but #/$defs/<name>, so an array index with a sign or a leading zero too.
                "../_shared/ids.schema.yaml#/anyOf/0", "../_shared/ids.schema.yaml#/anyOf/-1",
                "../_shared/ids.schema.yaml#/anyOf/01")),
            ("'https://[bad'", f"{at}: $ref https://[bad {UNSUPPORTED}"),
        ]
        for target, message in cases:
            with self.subTest(target):
                event.write_text(modular.replace("../_shared/money.schema.yaml#/$defs/minor", target))
                result = self.check()
                self.assertEqual((result.returncode, self.errors(result)), (1, [message]))
                self.assertNotIn("Traceback", result.stderr)
        (shared / "money.schema.yaml").write_text("$defs:\n  minor: {$ref: '#/$defs/minor'}\n")
        event.write_text(modular)
        self.assertEqual(self.errors(self.check()),
                         ["events/_shared/money.schema.yaml: /$defs/minor/$ref: $ref #/$defs/minor: cyclic schema reference"])
        # Compatibility follows the modular reference at the merge base too.
        (shared / "money.schema.yaml").write_text("$defs:\n  minor: {type: integer, minimum: 0}\n")
        commit(self.estate)
        (shared / "money.schema.yaml").write_text("$defs:\n  minor: {type: integer, minimum: 1}\n")
        self.assertIn("events/commerce/order.placed.v1.schema.yaml: /properties/tax_minor: tightened minimum (0 -> 1)",
                      self.errors(self.check()))

    def test_each_schema_is_validated_once(self):
        self.example()
        os.chdir(self.estate)
        reads = []

        def read(path):
            if str(path).endswith(".schema.yaml"):
                reads.append(path)
            return path.read_text()

        with mock.patch("stringline.checker.schema_errors", wraps=schema_errors) as validated:
            found, *_ = check(checker.Estate(Path.cwd()), None, read=read)
        self.assertEqual([str(d) for d in found if d.severity == "error"], [])
        self.assertEqual((len(reads), len(set(reads))), (5, 5))
        # The event schema, the three sink payload schemas and the shared schema, however many fixtures each validates.
        self.assertTrue(all(call.kwargs.get("declared") for call in validated.call_args_list))
        self.assertEqual(validated.call_count, 6)  # The event's inlined schema is also checked once.

    def test_check_treats_shared_definitions_as_payload_schemas(self):
        self.example()
        shared = self.estate / "events/_shared"
        shared.mkdir()
        (shared / "money.schema.yaml").write_text(
            "$schema: https://json-schema.org/draft/2020-12/schema\n$defs:\n  minor: {type: integer, minimum: 0}\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_substitutions_stay_inside_the_estate(self):
        self.example()
        (self.tmp / "outside.txt").write_text("outside")
        catalog = self.estate / "services/commerce.checkout/catalog-info.yaml"
        (catalog.parent / "outside.txt").symlink_to(self.tmp / "outside.txt")
        original = catalog.read_text()

        def describe(target):
            catalog.write_text(original.replace("description: Checkout HTTP API.", f"description: {{$text: {target}}}"))
            return self.check()

        # Absolute paths, outside and inside the estate; .. and a symlink out of it.
        for target in ("/etc/hosts", str(self.estate / "AGENTS.md"), "../../../outside.txt", "./outside.txt"):
            result = describe(target)
            self.assertEqual(result.returncode, 1, target)
            self.assertIn(f"doc[2].metadata.description.$text: '{target}' is not a relative path inside the estate", result.stderr)
        result = describe("../../AGENTS.md")
        self.assertEqual(result.returncode, 0, result.stderr)
        # A symlink loop is no file, not a traceback.
        (catalog.parent / "loop").symlink_to("loop")
        result = describe("./loop")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("doc[2].metadata.description.$text: no file at ./loop", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_fixture_patterns_are_ecmascript(self):
        self.example()

        def edit(name, before, after):
            path = self.estate / name
            path.write_text(path.read_text().replace(before, after))

        # Python's \w matches é and ü; ECMAScript's, which check-jsonschema uses, does not.
        edit("sinks/schemas/segment_spec.order_completed.schema.yaml", "order_id: {type: string, minLength: 1}",
             r"order_id: {type: string, minLength: 1, pattern: '^[\w-]+$'}")
        for name in ("input.json", "expected.json"):
            edit(f"sinks/fixtures/segment_spec/order_completed.basic/{name}", "order-100", "ordér-100")
        edit("events/commerce/order.placed.v1.schema.yaml", "customer_id: {type: string, minLength: 1,",
             r"customer_id: {type: string, minLength: 1, pattern: '^[\w-]+$',")
        edit("events/fixtures/commerce/order.placed.v1/basic.json", "customer-7", "cüstomer-7")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn(r'expected.json: $.order_id: fails pattern: "^[\\w-]+$"', result.stderr)
        self.assertIn(r'basic.json: $.customer_id: fails pattern: "^[\\w-]+$"', result.stderr)

    def test_invalid_patterns_are_reported_once(self):
        self.example()
        event, sink = "events/commerce/order.placed.v1.schema.yaml", "sinks/schemas/segment_spec.order_completed.schema.yaml"
        for name, before, after in ((event, "customer_id: {type: string,", "customer_id: {type: string, pattern: '[',"),
                                    (event, "additionalProperties: true", "patternProperties: {'[': {type: integer}, 'a{4294967296}': {type: integer}}"),
                                    (sink, "order_id: {type: string,", "order_id: {type: string, pattern: '[',")):
            path = self.estate / name
            path.write_text(path.read_text().replace(before, after))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.errors(result), [
            f"{event}: /patternProperties/[: invalid regular expression '[': unterminated character set at position 0",
            f"{event}: /patternProperties/a{{4294967296}}: invalid regular expression 'a{{4294967296}}': the repetition number is too large",
            f"{event}: /properties/customer_id/pattern: invalid regular expression '[': Unbalanced bracket",
            f"{sink}: /properties/order_id/pattern: invalid regular expression '[': Unbalanced bracket"])

    def test_closed_objects_and_pattern_properties_match_keys_alike(self):
        self.example()
        schema = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        original = schema.read_text()
        fixture.write_text(fixture.read_text().replace('"order_id"', '"custom_é": "oops",\n  "order_id"'))
        for keyword in ("additionalProperties", "unevaluatedProperties"):
            with self.subTest(keyword):
                schema.write_text(original.replace("additionalProperties: true",
                                                   f"{keyword}: false\npatternProperties:\n  '^custom_\\w+$': {{type: integer}}"))
                check, make = self.check(), self.make("check")
                self.assertEqual((check.returncode, make.returncode), (1, 2))
                for result in (check, make):
                    self.assertIn("basic.json: $['custom_é']: fails type: \"integer\"", result.stderr)

    def test_event_fixtures_are_namespaced(self):
        self.example()
        # A second namespace declares the same <entity>.<action> with another required property.
        source = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        (self.estate / "events/b2b").mkdir()
        (self.estate / "events/b2b/order.placed.v1.schema.yaml").write_text(
            source.replace("commerce/order.placed", "b2b/order.placed").replace("title: commerce.", "title: b2b.")
            .replace("required: [order_id,", "required: [po_number, order_id,"))
        basic = json.loads((self.estate / "events/fixtures/commerce/order.placed.v1/basic.json").read_text())
        b2b = self.estate / "events/fixtures/b2b/order.placed.v1"
        b2b.mkdir(parents=True)
        (b2b / "basic.json").write_text(json.dumps(basic | {"po_number": "po-1"}))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Each namespace's fixtures meet only its own schema; a fixture at the 0.1 path is read by no event.
        (b2b / "missing.json").write_text(json.dumps(basic))
        (self.estate / "events/fixtures/order.placed.v1").mkdir()
        (self.estate / "events/fixtures/order.placed.v1/basic.json").write_text(json.dumps(basic))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.errors(result), [
            "events/fixtures/b2b/order.placed.v1/missing.json: $: 'po_number' is a required property",
            "events/fixtures/order.placed.v1/basic.json: no event major reads this fixture; "
            "use events/fixtures/<namespace>/<entity>.<action>.v<major>/"])

    def test_fixture_history_follows_the_move_to_namespaced_folders(self):
        self.example()
        fixtures = self.estate / "events/fixtures"
        # The merge base has the 0.1 layout, events/fixtures/<entity>.<action>.v<major>/.
        (fixtures / "commerce/order.placed.v1").rename(fixtures / "order.placed.v1")
        commit(self.estate, "0.1 layout")
        (fixtures / "order.placed.v1").rename(fixtures / "commerce/order.placed.v1")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        basic = fixtures / "commerce/order.placed.v1/basic.json"
        payload = basic.read_text()
        basic.unlink()
        self.assertEqual(self.errors(self.check()), [
            "events/fixtures/commerce/order.placed.v1/basic.json: removed historical fixture "
            "(events/fixtures/order.placed.v1/basic.json at the merge base)"])
        # A tightened schema with fixtures that meet it: the payloads at the old path are replayed against it.
        cloudevent = fixtures / "commerce/order.placed.v1/placed.cloudevent.json"
        basic.write_text(payload.replace('"customer-7"', '"c-7"'))
        cloudevent.write_text(cloudevent.read_text().replace('"customer-7"', '"c-7"'))
        schema = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        schema.write_text(schema.read_text().replace("customer_id: {type: string, minLength: 1,",
                                                     "customer_id: {type: string, minLength: 1, maxLength: 3,"))
        errors = self.errors(self.check())
        for name in ("basic.json", "placed.cloudevent.json"):
            self.assertIn(f"events/fixtures/order.placed.v1/{name} (merge-base): $.customer_id: fails maxLength: 3", errors)

    def test_an_invalid_schema_skips_only_the_compatibility_check(self):
        self.example()
        commit(self.estate)
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        original = event.read_text()
        invalid = original.replace("customer_id: {type: string, minLength: 1,", 'customer_id: {type: string, minLength: "bad",')
        (self.estate / "events/fixtures/commerce/order.placed.v1/basic.json").unlink()
        message = "events/commerce/order.placed.v1.schema.yaml: /properties/customer_id/minLength: invalid schema: " \
                  "'bad' is not of type 'integer'"
        event.write_text(invalid)
        self.assertEqual(self.errors(self.check()), [
            message, "events/fixtures/commerce/order.placed.v1/basic.json: removed historical fixture"])
        # Nor is a schema compared with an invalid one at the merge base.
        git(self.estate, "commit", "-q", "-am", "invalid")
        event.write_text(original)
        self.assertEqual(self.errors(self.check()), [])

    def test_personal_data_review_at_a_ref_and_in_a_shared_definition(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event = self.estate / name
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "  unit: {type: integer, minimum: 0}\n")
        original = "unit_net_minor: {$ref: ../_shared.schema.yaml#/$defs/money_minor}"
        plain = original.replace("$defs/money_minor", "$defs/unit")
        event.write_text(event.read_text().replace(original, plain))
        labelled = plain[:-1] + ", x-personal-data: indirect}"
        commit(self.estate)
        event.write_text(event.read_text().replace(plain, labelled))
        self.assertEqual(self.reviewed(False), ([], []))
        commit(self.estate, "label beside reference")
        event.write_text(event.read_text().replace(labelled, plain))
        at = "/properties/items/items/properties/unit_net_minor"
        self.assertEqual(self.reviewed(False), ([f"SL-EVO-002 {name}: {at}: lowered x-personal-data "
                                                 "(indirect -> none) requires schema-change-reviewed"], []))
        self.assertEqual(self.reviewed(True), ([], []))
        shared.write_text(shared.read_text().replace("unit: {", "unit: {x-personal-data: direct, "))
        self.assertEqual(self.reviewed(False), ([], []))
        commit(self.estate, "label in shared definition")
        shared.write_text(shared.read_text().replace("x-personal-data: direct", "x-personal-data: indirect"))
        self.assertEqual(self.reviewed(False), ([f"SL-EVO-002 {name}: {at}: lowered x-personal-data "
                                                 "(direct -> indirect) requires schema-change-reviewed"], []))
        self.assertEqual(self.reviewed(True), ([], []))
        # A constraint beside a $ref is compared as before.
        event.write_text(event.read_text().replace(plain, plain[:-1] + ", maxLength: 2}"))
        self.assertIn("SL-EVO-001", self.check().stderr)

    def test_a_merge_base_git_cannot_read_fails_the_check(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event = self.estate / name
        base = commit(self.estate)
        event.write_text(event.read_text().replace("  status: active\n", "  status: draft\n"))
        real = checker.git
        for fails in (False, True):
            with self.subTest(fails=fails):
                calls = []

                def git_show(*args, **kwargs):
                    if args == ("show", f"{base}:./{name}"):
                        calls.append(args)
                        if fails and len(calls) == 1:
                            raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: EXAMPLE_ONLY")
                    return real(*args, **kwargs)

                with contextlib.chdir(self.estate), mock.patch.object(checker, "git", git_show):
                    found = check(checker.Estate(Path.cwd()), base, reviewed=True)[0]
                errors = [(d.code, d.file, d.message) for d in found if d.severity == "error"]
                # Git reads the file once; a failed read fails the check without Git's words, whatever a retry finds.
                self.assertEqual(errors, [
                    ("SL-READ-004", f"{name} (merge-base)", "Git could not read it at the merge base; run the check again")
                ] if fails else [
                    ("SL-EVO-006", name, "was active at the merge base and may not become draft; publish a new major")])
                self.assertEqual(len(calls), 2 if fails else 1)
                self.assertNotIn("EXAMPLE_ONLY", str(found))

    def test_a_draft_major_changes_freely_until_it_is_published(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event = self.estate / name
        published = event.read_text()
        draft = published.replace("  status: active\n", "  status: draft\n")
        fixtures = self.estate / "events/fixtures/commerce/order.placed.v1"
        # A new major may start as a draft.
        event.write_text(draft)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        commit(self.estate)
        # Draft at the merge base: a breaking change and a removed fixture pass, also as the same change publishes it.
        breaking = published.replace("placed_at: {type: string, format: date-time}",
                                     "placed_at: {type: string, format: date-time, maxLength: 40}")
        (fixtures / "basic.json").unlink()
        for text in (breaking.replace("status: active", "status: draft"), breaking):
            with self.subTest(text.count("draft")):
                event.write_text(text.replace("x-personal-data: indirect", "x-personal-data: none"))
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
        # Every other check still runs on a draft: fixtures against the current schema, references and naming.
        event.write_text(breaking.replace("status: active", "status: draft")
                         .replace("owner: group:default/commerce", "owner: group:default/nobody")
                         .replace("  placed_at:", "  PlacedAt: {type: string}\n  placed_at:"))
        (fixtures / "late.json").write_text(json.dumps(
            json.loads((fixtures / "placed.cloudevent.json").read_text())["data"] | {"placed_at": "2026-01-01T00:00:00.00000000000000000000000Z"}))
        self.assertEqual(self.errors(self.check()), [
            f"{name}: /properties/PlacedAt: invalid property name PlacedAt",
            "events/fixtures/commerce/order.placed.v1/late.json: $.placed_at: fails maxLength: 40",
            f"{name}:x-event.owner: dangling reference group:default/nobody"])
        (fixtures / "late.json").unlink()
        # A draft major at the merge base may be deleted.
        event.write_text(draft)
        (self.estate / "events/commerce/order.placed.v2.schema.yaml").write_text(draft.replace("/v1.json", "/v2.json"))
        commit(self.estate)
        (self.estate / "events/commerce/order.placed.v2.schema.yaml").unlink()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Once published, the evolution rules hold, and a major never becomes draft again, not even with the label.
        for status in ("active", "retired"):
            with self.subTest(status):
                event.write_text(published.replace("status: active", f"status: {status}"))
                commit(self.estate, status)
                event.write_text(breaking.replace("status: active", "status: draft"))
                for reviewed in ("0", "1"):
                    result = cli("check", "--root", str(self.estate), cwd=self.tmp, env={"SCHEMA_CHANGE_REVIEWED": reviewed})
                    self.assertEqual(self.errors(result), [
                        f"{name}:x-event.status: was {status} at the merge base and may not become draft; publish a new major",
                        f"{name}: /properties/placed_at: tightened maxLength (inf -> 40)"])
        event.unlink()
        self.assertIn(f"{name}: removed event major", self.errors(self.check()))

    def test_no_invalid_schema_hides_a_removed_fixture(self):
        self.example()
        commit(self.estate)
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        name = "events/commerce/order.placed.v1.schema.yaml"
        original = event.read_text()
        (self.estate / "events/fixtures/commerce/order.placed.v1/basic.json").unlink()
        removed = "events/fixtures/commerce/order.placed.v1/basic.json: removed historical fixture"
        # A null title, a schema that is no mapping, and one whose reference names nothing.
        cases = (
            (original.replace("title: commerce.order.placed", "title: null"),
             [f"{name}: /title: invalid schema: None is not of type 'string'", f"{name}: title must be commerce.order.placed",
              "events/fixtures/commerce/order.placed.v1/placed.cloudevent.json: CloudEvents type or dataschema differs from event"]),
            ("[]\n", [f"{name}: a schema must be a mapping or a boolean"]),
            (original.replace("type: object\nrequired", "$ref: '#/$defs/nothing'\ntype: object\nrequired"),
             [f"{name}: /$ref: $ref #/$defs/nothing: {name} has nothing at /$defs/nothing"]),
        )
        for text, errors in cases:
            with self.subTest(text[:40]):
                event.write_text(text)
                result = self.check()
                self.assertNotIn("unexpected structure", result.stderr)
                self.assertEqual(self.errors(result), [*errors, removed])

    def test_every_failure_names_its_file(self):
        self.example()

        def edit(name, before, after):
            path = self.estate / name
            text = path.read_text()
            self.assertIn(before, text, name)
            path.write_text(text.replace(before, after, 1))

        with (self.estate / "org/catalog-info.yaml").open("a") as catalog:
            catalog.write("---\n")  # an empty last document
        (self.estate / "context/commerce/order.md").write_text("---\n---\n# Order\n")
        edit("contracts/commerce/orders.odcs.yaml", "{property: owner,", "{property: owner")
        edit("events/commerce/order.placed.v1.schema.yaml", "type: object\nrequired", "type: objekt\nrequired")
        (self.estate / "events/fixtures/commerce/order.placed.v1/cut.json").write_text('{"order_id":')
        edit("sinks/segment_spec.yaml", "enabled: true\n", "")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.maxDiff = None
        self.assertEqual(self.errors(result), [
            "org/catalog-info.yaml:doc[6]: the document is empty",
            "context/commerce/order.md: the frontmatter is empty",
            "contracts/commerce/orders.odcs.yaml: invalid YAML at line 14, column 27: "
            "expected ',' or '}', but got ':'",
            "events/commerce/order.placed.v1.schema.yaml: /type: invalid schema: "
            "'objekt' is not valid under any of the given schemas",
            "events/fixtures/commerce/order.placed.v1/cut.json: invalid JSON: Expecting value: line 1 column 13 (char 12)",
            "sinks/segment_spec.yaml: 'enabled' is a required property"])
        (self.estate / "stringline.yaml").write_text(f'stringline: "{PIN}"\n---\norg: acme\n')
        result = self.check()
        self.assertEqual((result.returncode, result.stderr.splitlines()[-1]),
                         (1, "SL-MAN-001 stringline.yaml: invalid YAML at line 2, column 1"))

    def test_a_contract_names_the_datasets_it_is_built_from(self):
        self.example()

        def contract(name, *sources):
            (self.estate / f"contracts/commerce/{name}.odcs.yaml").write_text(
                f"apiVersion: v3.2.0\nkind: DataContract\nid: dataset:commerce/{name}\ndomain: commerce\n"
                f"name: {name}\nversion: 1.0.0\nstatus: active\ncustomProperties:\n"
                '  - {property: owner, value: "group:default/commerce", vendor: acme}\n'
                + "".join(f"  - {{property: sourceDataset, value: {source}, vendor: acme}}\n" for source in sources) +
                '  - {property: retention, value: "dataset:commerce/nothing", vendor: acme}\n'
                f"schema:\n  - name: {name}\n    properties:\n"
                "      - {name: day, logicalType: date, customProperties: [{property: personalData, value: none}]}\n")

        name = "contracts/commerce/daily_revenue.odcs.yaml"
        contract("daily_revenue", '"dataset:commerce/orders"', '"dataset:commerce/refunds"')
        # Each sourceDataset is a typed reference, as sourceEvent is; other custom properties are not read.
        self.assertEqual(self.errors(self.check()), [
            f"{name}:customProperties[2].value (sourceDataset): dangling reference dataset:commerce/refunds"])
        contract("daily_revenue", '"dataset:commerce/orders"', '"event:commerce/order.placed"')
        self.assertEqual(self.errors(self.check()), [
            f"{name}:customProperties[2].value (sourceDataset): expected dataset, got event (event:commerce/order.placed)"])
        # An invalid value is never printed: it may be any text, a list too.
        for value in ('"https://EXAMPLE_ONLY.invalid"', "[EXAMPLE_ONLY]"):
            with self.subTest(value):
                contract("daily_revenue", '"dataset:commerce/orders"', value)
                result = self.check()
                self.assertEqual(self.errors(result), [
                    f"{name}:customProperties[2].value (sourceDataset): invalid reference; expected a "
                    "<kind>:<namespace>/<name> ID of kind dataset"])
                self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)
        # Two upstreams, each with its own incoming reference.
        contract("refunds")
        contract("daily_revenue", '"dataset:commerce/orders"', '"dataset:commerce/refunds"')
        result = cli("index", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        definitions = json.loads(result.stdout)["definitions"]
        self.assertEqual(definitions["dataset:commerce/orders"]["referenced_by"], [
            f"{name}:customProperties[1].value (sourceDataset)", "policies/commerce.cedar:policy[0].Dataset",
            "semantic/commerce.ossie.yaml:datasets[0].name", "sinks/bigquery.yaml:mappings[0].lands_in",
            "sinks/crm.yaml:mappings[0].dataset"])
        self.assertEqual(definitions["dataset:commerce/refunds"]["referenced_by"], [
            f"{name}:customProperties[2].value (sourceDataset)"])

    def test_an_odcs_description_is_optional(self):
        self.example()
        contract = self.estate / "contracts/commerce/orders.odcs.yaml"
        text = contract.read_text()
        start, end = text.index("description:\n"), text.index("customProperties:\n")
        contract.write_text(text[:start] + text[end:])
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cedar_references_survive_comments_strings_and_missing_ids(self):
        self.example()
        with (self.estate / "policies/commerce.cedar").open("a") as policies:
            policies.write('\n'.join([
                '',
                'permit (principal in Acme::Group::"group:default/nobody", action,',
                '        resource == Acme::Dataset::"dataset:commerce/missing_ds");',
                '',
                '// permit (principal in Acme::Group::"group:default/commented_out", action, resource);',
                '@id("commerce.semicolons")',
                'permit (',
                '  principal,',
                '  action, // a;b',
                '  resource == Acme::Dataset::"dataset:commerce/after_comment"',
                ') when { context.note == "x;y" && resource in [Acme::Dataset::"dataset:commerce/after_string"] };',
                '']))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.errors(result), [
            'policies/commerce.cedar: policy[2] needs @id("<namespace>.<name>")',
            "policies/commerce.cedar:policy[2].Group: dangling reference group:default/nobody",
            "policies/commerce.cedar:policy[2].Dataset: dangling reference dataset:commerce/missing_ds",
            "policies/commerce.cedar:policy[3].Dataset: dangling reference dataset:commerce/after_comment",
            "policies/commerce.cedar:policy[3].Dataset: dangling reference dataset:commerce/after_string"])

    def test_cedar_escapes_are_decoded(self):
        self.example()
        policies = self.estate / "policies/commerce.cedar"
        original = policies.read_text()
        policies.write_text(original.replace('@id("commerce.orders_agent_read")', r'@id("commerce.\u{6f}rders_agent_read")')
                            .replace('"dataset:commerce/orders"', r'"dataset:commerce/\x6frders"'))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        index = json.loads(cli("index", "--root", str(self.estate), cwd=self.tmp).stdout)["definitions"]
        self.assertEqual(index["policy:commerce/orders_agent_read"]["definitions"], ["policies/commerce.cedar"])
        self.assertIn("policies/commerce.cedar:policy[0].Dataset", index["dataset:commerce/orders"]["referenced_by"])
        # A decoded ID is checked like any other; an escape Cedar rejects stops the file.
        for literal, message in ((r'"dataset:commerce/\u{6f}rders_gone"',
                                  "policies/commerce.cedar:policy[0].Dataset: dangling reference dataset:commerce/orders_gone"),
                                 (r'"dataset:commerce/\qrders"', r'policies/commerce.cedar: invalid escape \q in "dataset:commerce/\qrders"'),
                                 (r'"dataset:commerce/\u{d800}"',
                                  r'policies/commerce.cedar: invalid escape \u{d800} in "dataset:commerce/\u{d800}"')):
            with self.subTest(literal):
                policies.write_text(original.replace('"dataset:commerce/orders"', literal))
                self.assertEqual(self.errors(self.check()), [message])
        # Underscores may separate the hex digits of \u{...} after the first, as Cedar 4.15 accepts; at most 6 digits count.
        for escape in ("6_f", "6__f", "6f_", "0_0_0_0_6f", "6_F"):
            with self.subTest(escape):
                policies.write_text(original.replace('@id("commerce.orders_agent_read")', rf'@id("commerce.\u{{{escape}}}rders_agent_read")')
                                    .replace('"dataset:commerce/orders"', rf'"dataset:commerce/\u{{{escape}}}rders"'))
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
        for escape in ("_6f", "000006f", "_"):
            with self.subTest(escape):
                literal = rf'"dataset:commerce/\u{{{escape}}}rders"'
                policies.write_text(original.replace('"dataset:commerce/orders"', literal))
                self.assertEqual(len(self.errors(self.check())), 1)
                self.assertIn("policies/commerce.cedar: invalid escape \\u", self.errors(self.check())[0])

    def test_make_policy_needs_cedar_unless_turned_off(self):
        self.example()
        args = ["check", "VACUUM=true", "OSSIE=true"]
        result = self.make(*args, "CEDAR=/nonexistent/cedar")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("SL-TOOL-002", result.stderr)
        result = self.make(*args, "CEDAR=false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("NOT RUN: Cedar validation is off (CEDAR=false)", result.stdout)

    def test_format_output_prints_only_on_failure(self):
        self.example()
        stand_in = self.tmp / "cedar"
        script(stand_in, '#!/bin/sh\n[ "$1" = format ] && echo format-output && exit "${UNFORMATTED:-0}"\nexit 0\n')
        args = ["check", "VACUUM=true", "OSSIE=true", f"CEDAR={stand_in}"]
        result = self.make(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("format-output", result.stdout + result.stderr)
        result = self.make(*args, env={"UNFORMATTED": "1"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("cedar format exited 1: format-output", result.stderr)

    def test_install_tools_reports_download_failure_details(self):
        url = ("https://github.com/cedar-policy/cedar/releases/download/cedar-policy-cli-v4.15.0/"
               "cedar-policy-cli-x86_64-unknown-linux-gnu.tar.xz")
        for error, detail in (
            (URLError(TimeoutError("connect timed out")), "connect timed out"),
            (HTTPError(url, 503, "Service Unavailable", {}, None), "HTTP Error 503: Service Unavailable"),
        ):
            with self.subTest(detail=detail):
                with (mock.patch("platform.system", return_value="Linux"),
                      mock.patch("platform.machine", return_value="x86_64"),
                      mock.patch("urllib.request.urlopen", side_effect=error),
                      contextlib.redirect_stderr(io.StringIO()) as stderr,
                      self.assertRaises(SystemExit) as result):
                    main(["install-tools"])
                self.assertEqual(result.exception.code, 1)
                self.assertIn(f"SL-TOOL-002 stringline: cedar: {url}", stderr.getvalue())
                self.assertIn(detail, stderr.getvalue())

    def test_install_tools_reports_interrupted_download(self):
        for error, detail in (
            (TimeoutError("read timed out"), "read timed out"),
            (IncompleteRead(b"abc", 100), "IncompleteRead(3 bytes read, 100 more expected)"),
        ):
            response = io.BytesIO()
            response.read = mock.Mock(side_effect=error)
            with self.subTest(detail=detail):
                with (mock.patch("platform.system", return_value="Linux"),
                      mock.patch("platform.machine", return_value="x86_64"),
                      mock.patch("urllib.request.urlopen", return_value=response),
                      contextlib.redirect_stderr(io.StringIO()) as stderr,
                      self.assertRaises(SystemExit) as result):
                    main(["install-tools"])
                self.assertEqual(result.exception.code, 1)
                self.assertIn("SL-TOOL-002 stringline: cedar: https://github.com/cedar-policy/", stderr.getvalue())
                self.assertIn(detail, stderr.getvalue())

    def test_install_tools_distinguishes_short_http_transfer_from_wrong_digest(self):
        class Release(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response_only(200)
                if self.path != "/unknown-length":
                    self.send_header("Content-Length", "103" if self.path == "/short" else "3")
                self.end_headers()
                self.wfile.write(b"abc")

        dest = self.tmp / "bin"
        script(dest / "cedar", "#!/bin/sh\necho existing\n")
        before = snapshot(dest)
        machine = ("Linux", "x86_64")
        expected = hashlib.sha256(b"a different payload").hexdigest()
        with HTTPServer(("127.0.0.1", 0), Release) as server, ThreadPoolExecutor(1) as pool:
            pool.submit(server.serve_forever)
            try:
                for path, detail in (("short", "100 bytes missing"), ("complete", "SHA-256 mismatch"),
                                     ("unknown-length", "SHA-256 mismatch")):
                    url = f"http://127.0.0.1:{server.server_port}/{path}"
                    with self.subTest(path=path):
                        with (mock.patch.dict("stringline.tools.RELEASES", {"cedar": (url, "cedar", {machine: ("x", expected)})}),
                              mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "CEDAR_DIR": str(dest)}),
                              mock.patch("platform.system", return_value=machine[0]),
                              mock.patch("platform.machine", return_value=machine[1]),
                              contextlib.redirect_stderr(io.StringIO()) as stderr,
                              self.assertRaises(SystemExit) as result):
                            main(["install-tools"])
                        self.assertEqual(result.exception.code, 1)
                        prefix = "SL-TOOL-002 stringline: cedar: "
                        if path == "short":
                            prefix += f"{url}: "
                        self.assertIn(prefix, stderr.getvalue())
                        self.assertIn(detail, stderr.getvalue())
                        self.assertEqual(snapshot(dest), before)
            finally:
                server.shutdown()

    def test_install_tools_rejects_a_wrong_digest(self):
        dest = self.tmp / "bin"
        script(dest / "cedar", "#!/bin/sh\necho existing\n")
        before = snapshot(dest)
        stderr = io.StringIO()
        with (mock.patch.dict(os.environ, {f"{tool}_DIR": str(dest) for tool in ("CEDAR", "OASDIFF", "VACUUM")}),
              mock.patch("platform.system", return_value="Linux"),
              mock.patch("platform.machine", return_value="x86_64"),
              mock.patch("urllib.request.urlopen", return_value=io.BytesIO(b"tampered")) as download,
              contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as result):
            main(["install-tools"])
        self.assertEqual(result.exception.code, 1, stderr.getvalue())
        self.assertIn("SL-TOOL-002", stderr.getvalue())
        self.assertIn("SHA-256 mismatch", stderr.getvalue())
        download.assert_called_once_with(
            "https://github.com/cedar-policy/cedar/releases/download/cedar-policy-cli-v4.15.0/"
            "cedar-policy-cli-x86_64-unknown-linux-gnu.tar.xz", timeout=60)
        self.assertEqual(snapshot(dest), before)

        # A bad last archive must also leave every existing binary untouched.
        from stringline.tools import RELEASES

        machine = ("Linux", "x86_64")
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as bundle:
            for name in ("cedar-policy-cli-x86_64-unknown-linux-gnu/cedar", "oasdiff"):
                entry = tarfile.TarInfo(name)
                entry.size = 3
                bundle.addfile(entry, io.BytesIO(b"new"))
        payload = archive.getvalue()
        pins = {}
        for name in ("cedar", "oasdiff"):
            url, member, targets = RELEASES[name]
            target, _ = targets[machine]
            pins[name] = (url, member, {machine: (target, hashlib.sha256(payload).hexdigest())})
        stderr = io.StringIO()
        with (mock.patch.dict(RELEASES, pins),
              mock.patch.dict(os.environ, {f"{tool}_DIR": str(dest) for tool in ("CEDAR", "OASDIFF", "VACUUM")}),
              mock.patch("platform.system", return_value=machine[0]),
              mock.patch("platform.machine", return_value=machine[1]),
              mock.patch("urllib.request.urlopen", side_effect=[io.BytesIO(payload), io.BytesIO(payload),
                                                                io.BytesIO(b"tampered")]) as download,
              contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as result):
            main(["install-tools"])
        self.assertEqual(result.exception.code, 1, stderr.getvalue())
        self.assertIn("SL-TOOL-002 stringline: vacuum: SHA-256 mismatch", stderr.getvalue())
        self.assertEqual(download.call_count, 3)
        self.assertEqual(snapshot(dest), before)

    def test_install_tools_reports_invalid_destination(self):
        dest = self.tmp / "not-a-directory"
        dest.write_text("existing file")

        def stage(_archive, _url, _digest, _member, binary):
            binary.write_bytes(b"fixture")

        stderr = io.StringIO()
        with (mock.patch("stringline.tools.stage_binary", side_effect=stage),
              mock.patch("platform.system", return_value="Linux"),
              mock.patch("platform.machine", return_value="x86_64"),
              mock.patch.dict(os.environ, {"CEDAR_DIR": str(dest)}),
              contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as result):
            main(["install-tools"])
        self.assertEqual(result.exception.code, 1, stderr.getvalue())
        self.assertIn("SL-TOOL-002 stringline: cedar:", stderr.getvalue())
        self.assertEqual(dest.read_text(), "existing file")

    def test_make_install_ci_downloads_only_the_binaries_the_estate_uses(self):
        bin_ = self.tmp / "bin"
        script(bin_ / "pipx", "#!/bin/sh\nexit 0\n")
        # Refuse every release request without depending on external network access.
        offline = {"https_proxy": "http://127.0.0.1:1", "no_proxy": "",
                   "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}
        result = self.make("install-ci", env=offline)
        self.assertEqual(result.returncode, 0, result.stderr)

        with contextlib.chdir(self.estate), mock.patch("stringline.cli.install_tools") as install:
            (self.estate / "policies").mkdir()
            policy = self.estate / "policies/example.cedar"
            policy.touch()
            self.assertEqual(run(["install-tools", "--estate"]), 0)
            install.assert_called_once_with(("cedar",))
            install.reset_mock()
            policy.unlink()
            service = self.estate / "services/example"
            service.mkdir()
            (service / "openapi.yaml").touch()
            self.assertEqual(run(["install-tools", "--estate"]), 0)
            install.assert_called_once_with(("oasdiff", "vacuum"))

    @unittest.skipIf(os.geteuid() == 0, "permission checks require an unprivileged user")
    def test_full_check_does_not_read_an_unused_binary_directory(self):
        home = self.tmp / "home"
        bin_ = home / ".local/bin"
        bin_.mkdir(parents=True)
        bin_.chmod(0)
        self.addCleanup(bin_.chmod, 0o700)
        result = cli("check", "--full", cwd=self.estate, env={"HOME": str(home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agents install: passed", result.stdout)
        self.example()
        result = self.make("check", "CEDAR=true", "VACUUM=true", "OSSIE=true", env={"HOME": str(home)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sink_mappings_name_their_event_major(self):
        self.example()
        # A breaking v2 renames order_id while v1 stays active.
        v1 = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        (self.estate / "events/commerce/order.placed.v2.schema.yaml").write_text(
            v1.replace("/v1.json", "/v2.json").replace("required: [order_id,", "required: [order_uuid,")
            .replace("  order_id: {$ref", "  order_uuid: {$ref"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        sink = self.estate / "sinks/segment_spec.yaml"
        original = sink.read_text()
        cases = [
            (original.replace("    major: 1\n", ""),
             "sinks/segment_spec.yaml: mappings[0] needs major, the event major it maps"),
            (original.replace("    major: 1\n", "    major: 3\n"),
             "sinks/segment_spec.yaml: mappings[0] maps event:commerce/order.placed v3, which no events/ file declares"),
            # The v1 input does not meet v2; a v2 mapping of the same name is no collision.
            (original + "  - {event: event:commerce/order.placed, major: 2, name: Order Completed,\n"
                        "     payload_schema: sinks/schemas/segment_spec.order_completed.schema.yaml,\n"
                        "     fixtures: [sinks/fixtures/segment_spec/order_completed.basic]}\n",
             "sinks/fixtures/segment_spec/order_completed.basic/input.json: $: 'order_uuid' is a required property"),
        ]
        for text, message in cases:
            with self.subTest(message):
                sink.write_text(text)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.errors(result), [message])

    def test_sink_pairs_follow_the_declared_property_transform(self):
        self.example()
        (self.estate / "sinks/schemas/warehouse.order_placed.schema.yaml").write_text("type: object\n")
        (self.estate / "sinks/warehouse.yaml").write_text(
            "sink: warehouse\nenabled: true\nname_transform: identity\nproperty_transform: identity\nmappings:\n"
            "  - {event: event:commerce/order.placed, major: 1, name: order_placed,\n"
            "     payload_schema: sinks/schemas/warehouse.order_placed.schema.yaml,\n"
            "     fixtures: [sinks/fixtures/warehouse/order_placed.basic]}\n")
        pair = self.estate / "sinks/fixtures/warehouse/order_placed.basic"
        pair.mkdir(parents=True)
        source = self.estate / "sinks/fixtures/segment_spec/order_completed.basic/input.json"
        shutil.copy(source, pair / "input.json")
        (pair / "expected.json").write_text(source.read_text().replace('"net_minor": 2000', '"net_minor": 2420'))
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("sinks/fixtures/warehouse/order_placed.basic: expected.json differs from input.json under "
                      "property_transform: identity", result.stderr)
        shutil.copy(source, pair / "expected.json")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Equal as JSON: a boolean is no number at any depth, and 1 equals 1.0.
        data = json.loads(source.read_text())
        for extra_in, extra_out, differs in (({"flag": True}, {"flag": 1}, True),
                                             ({"tags": [{"on": False}]}, {"tags": [{"on": 0}]}, True),
                                             ({"count": 1}, {"count": 1.0}, False)):
            with self.subTest(extra_out):
                (pair / "input.json").write_text(json.dumps(data | extra_in))
                (pair / "expected.json").write_text(json.dumps(data | extra_out))
                result = self.check()
                self.assertEqual((result.returncode, "differs from input.json" in result.stderr), (int(differs), differs),
                                 result.stderr)
        shutil.copy(source, pair / "input.json")
        shutil.copy(source, pair / "expected.json")
        result = self.check()
        # A sink without a declared transform says that its pairs are only schema-checked.
        self.assertEqual([line for line in result.stderr.splitlines() if "schema-checked only" in line],
                         [f"note: SL-SNK-008 sinks/{sink}.yaml: fixture pairs are schema-checked only; "
                          "Stringline does not run this sink's adapter" for sink in ("crm", "segment_spec")])

    def checked(self):
        """The errors and the export of the estate, checked in process."""
        with contextlib.chdir(self.estate):
            found, _, _, exported = check(checker.Estate(Path.cwd()), None)
        return [str(d) for d in found if d.severity == "error"], exported

    def test_dataset_mappings_read_contract_columns(self):
        self.example()
        (self.estate / "sinks/bigquery.yaml").unlink()  # it lands in these columns, which has its own test
        contract, sink = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/crm.yaml"
        contract_text, sink_text = contract.read_text(), sink.read_text()
        fixture = self.estate / "sinks/fixtures/crm/order.basic/input.json"
        reads = "crm mapping 'order' reads column {!r}, which dataset:commerce/orders does not declare"
        cases = [
            # Columns match by physicalName, then name; the export keys them so and keeps the name for Cedar.
            ({contract: contract_text.replace("{name: net_minor,", "{name: net, physicalName: net_minor,")}, []),
            ({contract: contract_text.replace("{name: net_minor,", "{name: net_minor, physicalName: net,")},
             [f"SL-SNK-014 sinks/crm.yaml:mappings[0].fields[3]: {reads.format('net_minor')}",
              f"SL-SNK-014 sinks/fixtures/crm/order.basic/input.json: {reads.format('net_minor')}"]),
            ({fixture: fixture.read_text().replace('"currency"', '"currency_code"')},
             [f"SL-SNK-014 sinks/fixtures/crm/order.basic/input.json: {reads.format('currency_code')}"]),
            ({fixture: "[]"}, ["SL-READ-006 sinks/fixtures/crm/order.basic/input.json: the row must be a mapping"]),
            ({contract: contract_text.replace("{name: status,", "{name: status, physicalName: currency,")},
             ["SL-CON-004 contracts/commerce/orders.odcs.yaml:schema[0].properties[6]: "
              "columns 'currency' and 'status' share the match name 'currency'"]),
            ({sink: sink_text.replace("    name: order\n", "    event: event:commerce/order.placed\n    major: 1\n    name: order\n")},
             ["SL-SNK-013 sinks/crm.yaml: mappings[0] needs either event or dataset"]),
            ({sink: sink_text.replace("dataset:commerce/orders", "dataset:commerce/gone")},
             ["SL-REF-004 sinks/crm.yaml:mappings[0].dataset: dangling reference dataset:commerce/gone"]),
            ({sink: sink_text.replace("    name: order\n", "    name: order\n    implemented_by: component:commerce/checkout\n")}, []),
            ({sink: sink_text.replace("    name: order\n", "    name: order\n    implemented_by: api:commerce/checkout\n")},
             ["SL-REF-003 sinks/crm.yaml:mappings[0].implemented_by: expected component, got api (api:commerce/checkout)"]),
        ]
        originals = {file: file.read_text() for file in (contract, sink, fixture)}
        for edits, errors in cases:
            with self.subTest(errors):
                for file, text in originals.items():
                    file.write_text(edits.get(file, text))
                self.assertEqual(self.checked()[0], errors)
        for file, text in originals.items():
            file.write_text(text)
        contract.write_text(contract_text.replace("{name: net_minor,", "{name: net, physicalName: net_minor,"))
        self.assertEqual(self.checked()[1]["definitions"]["dataset:commerce/orders"]["columns"]["net_minor"]["name"], "net")

    def warehouse(self, fields, event_properties=""):
        """Add a sink that maps order.placed with fields and no payload rules; return its fixture pair's two files."""
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        anchor = "  placed_at: {type: string, format: date-time}\n"
        event.write_text(event.read_text().replace(anchor, anchor + event_properties))
        (self.estate / "sinks/schemas/warehouse.order.schema.yaml").write_text("type: object\n")
        (self.estate / "sinks/warehouse.yaml").write_text(
            "sink: warehouse\nenabled: true\nname_transform: explicit\nevents: [event:commerce/order.placed]\nmappings:\n"
            f"  - event: event:commerce/order.placed\n    major: 1\n    name: order\n    fields: {fields}\n"
            "    payload_schema: sinks/schemas/warehouse.order.schema.yaml\n"
            "    fixtures: [sinks/fixtures/warehouse/order.basic]\n")
        pair = self.estate / "sinks/fixtures/warehouse/order.basic"
        pair.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.estate / "sinks/fixtures/segment_spec/order_completed.basic/input.json", pair / "input.json")
        return pair / "input.json", pair / "expected.json"

    def test_an_event_mapping_lists_the_fields_it_copies(self):
        self.example()
        self.assertEqual(self.checked()[0], [])
        sink = self.estate / "sinks/bigquery.yaml"
        expected = self.estate / "sinks/fixtures/bigquery/order.basic/expected.json"
        sink_text, row = sink.read_text(), expected.read_text()
        at = "sinks/bigquery.yaml:mappings[0].fields"
        differs = ("SL-SNK-017 sinks/fixtures/bigquery/order.basic/expected.json: {!r} is not the value input.json holds "
                   "at {!r}, which sinks/bigquery.yaml:mappings[0].fields[{}] copies unchanged")
        cases = [
            # A source the event major does not declare, a target given twice and a value that is no copy.
            ({sink: sink_text.replace("[order_id, order_id]", "[order_uuid, order_id]")},
             [f"SL-SNK-015 {at}[0]: copies 'order_uuid', which event:commerce/order.placed v1 does not declare"]),
            ({sink: sink_text.replace("[net_minor, net_minor]", "[order_id, currency]")},
             [f"SL-SNK-016 {at}[3]: copies a second property to 'currency'", differs.format("currency", "order_id", 3)]),
            ({expected: row.replace('"customer_id": "customer-7"', '"customer_id": "customer-8"')},
             [differs.format("customer_id", "customer_id", 1)]),
            # true is no 1, and a key the payload lacks holds no value.
            ({expected: row.replace('"net_minor": 2000', '"net_minor": true')},
             ["SL-SNK-006 sinks/fixtures/bigquery/order.basic/expected.json: $.net_minor: fails type: \"integer\"",
              differs.format("net_minor", "net_minor", 3)]),
            ({expected: row.replace('"net_minor": 2000', '"net_minor": 2000.0')}, []),
            # What the mapping does not list is not compared: the loader sets status.
            ({sink: sink_text.replace("      - [net_minor, net_minor]\n", ""),
              expected: row.replace('"net_minor": 2000', '"net_minor": 1')}, []),
            # The same pair twice is one finding, as in a dataset mapping.
            ({sink: sink_text.replace("      - currency\n", "      - currency\n      - [currency, currency]\n")},
             [f"SL-READ-005 {at}[3]: repeats mappings[0].fields[2]"]),
            ({sink: sink_text.replace("      - currency\n", "      - [currency]\n")},
             [f"SL-READ-005 {at}[2]: must be a [source, target] pair"]),
            ({sink: sink_text.replace("      - currency\n", "      - [currency, 010]\n")},
             [f"SL-READ-005 {at}[2][1]: must be a string; quote it (YAML reads 10)"]),
        ]
        for edits, errors in cases:
            with self.subTest(errors):
                for file, text in ((sink, sink_text), (expected, row)):
                    file.write_text(edits.get(file, text))
                self.assertEqual(self.checked()[0], errors)
        sink.write_text(sink_text)
        expected.write_text(row)
        # The note says what a sink with fields leaves unchecked.
        self.assertIn("note: SL-SNK-008 sinks/bigquery.yaml: fixture pairs are schema-checked and the fields a mapping "
                      "lists are checked as copies, nothing else; Stringline does not run this sink's adapter",
                      self.check().stderr.splitlines())

    def test_a_field_source_may_be_a_json_pointer(self):
        self.example()
        with (self.estate / "stringline.yaml").open("a") as manifest:
            manifest.write("property_names: any\n")
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "  page: {type: object, properties: {path: {type: string}}}\n")
        # A nested property, one with / and ~ in its name, a null, and a property a $ref beside a rule declares.
        properties = ('  context:\n    type: object\n    properties:\n'
                      '      page: {$ref: "../_shared.schema.yaml#/$defs/page", minProperties: 1}\n'
                      '      "a/b~c": {type: string}\n      referrer: {type: [string, "null"]}\n')
        fields = "[[/context/page/path, page_path], [/context/a~1b~0c, odd], [/context/referrer, referrer], [/order_id, id]]"
        input_file, expected_file = self.warehouse(fields, properties)
        event = json.loads(input_file.read_text())
        context = {"page": {"path": "/checkout"}, "a/b~c": "x", "referrer": None}
        row = {"page_path": "/checkout", "odd": "x", "referrer": None, "id": "order-100"}
        differs = ("SL-SNK-017 sinks/fixtures/warehouse/order.basic/expected.json: {!r} is not the value input.json holds "
                   "at {!r}, which sinks/warehouse.yaml:mappings[0].fields[{}] copies unchanged")
        cases = [
            (context, row, []),
            (context, row | {"page_path": "/cart"}, [differs.format("page_path", "/context/page/path", 0)]),
            # A null is a value: the payload must hold it. A source input.json lacks is not compared.
            (context, {key: value for key, value in row.items() if key != "referrer"},
             [differs.format("referrer", "/context/referrer", 2)]),
            (context, row | {"referrer": ""}, [differs.format("referrer", "/context/referrer", 2)]),
            ({"page": {"path": "/checkout"}}, {"page_path": "/checkout", "id": "order-100"}, []),
            ({}, {"id": "order-100", "page_path": "left alone"}, []),
        ]
        for nested, payload, errors in cases:
            with self.subTest(payload):
                input_file.write_text(json.dumps(event | {"context": nested}))
                expected_file.write_text(json.dumps(payload))
                self.assertEqual(self.checked()[0], errors)
        # A pointer names declared properties all the way down; a plain source is one name, slashes and all.
        sink = self.estate / "sinks/warehouse.yaml"
        text = sink.read_text()
        at = "SL-SNK-015 sinks/warehouse.yaml:mappings[0].fields[0]: copies {}, which event:commerce/order.placed v1 does not declare"
        for source, shown in (("/context/page/title", "'/context/page/title'"), ("/items/0/sku", "'/items/0/sku'"),
                              ("/context/page/path/deeper", "'/context/page/path/deeper'"),
                              ("context/page/path", "a property"), ("/", "a property")):
            with self.subTest(source):
                sink.write_text(text.replace("[/context/page/path, page_path]", f'["{source}", page_path]'))
                self.assertEqual(self.checked()[0], [at.format(shown)])

    def test_a_field_no_fixture_pair_exercises_is_a_warning(self):
        self.example()
        input_file, expected_file = self.warehouse(
            "[[order_id, order_id], [note, note], [/gift/message, gift]]",
            "  note: {type: [string, 'null']}\n  gift: {type: object, properties: {message: {type: string}}}\n")
        expected_file.write_text('{"order_id": "order-100"}')

        def warned():
            result = self.check("--json")
            self.assertEqual(result.returncode, 0, result.stdout)
            return [(d["code"], d["file"], d["path"], d["message"]) for d in json.loads(result.stdout) if d["severity"] == "warning"]

        def unchecked(j, source):
            return ("SL-SNK-020", "sinks/warehouse.yaml", f"mappings[0].fields[{j}]",
                    f"no fixture pair of this mapping holds {source!r} in input.json, so the copy is not checked")

        self.assertEqual(warned(), [unchecked(1, "note"), unchecked(2, "/gift/message")])
        # One pair that holds the source is enough, and null is held; a parent without the property holds nothing.
        second = self.estate / "sinks/fixtures/warehouse/order.gift"
        second.mkdir()
        (second / "input.json").write_text(json.dumps(json.loads(input_file.read_text()) | {"note": None, "gift": {}}))
        (second / "expected.json").write_text('{"order_id": "order-100", "note": null}')
        sink = self.estate / "sinks/warehouse.yaml"
        pairs = "fixtures: [sinks/fixtures/warehouse/order.basic"
        self.assertIn(pairs + "]", sink.read_text())
        sink.write_text(sink.read_text().replace(pairs, pairs + ", sinks/fixtures/warehouse/order.gift"))
        self.assertEqual(warned(), [unchecked(2, "/gift/message")])
        # It is a warning in the same words while the sink is off.
        sink.write_text(sink.read_text().replace("enabled: true", "enabled: false"))
        self.assertEqual(warned(), [unchecked(2, "/gift/message")])
        (second / "input.json").write_text(json.dumps(json.loads(input_file.read_text()) | {"gift": {"message": "enjoy"}}))
        (second / "expected.json").write_text('{"order_id": "order-100", "gift": "enjoy"}')
        self.assertEqual(warned(), [unchecked(1, "note")])

    def test_an_event_mapping_names_the_dataset_it_lands_in(self):
        self.example()
        contract, sink = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/bigquery.yaml"
        contract_text, sink_text = contract.read_text(), sink.read_text()
        column = ("      - {name: tax_minor, logicalType: integer, physicalType: INT64, required: true,\n"
                  "         customProperties: [{property: personalData, value: none, vendor: acme}]}\n")
        self.assertIn(column, contract_text)
        lands = ("SL-SNK-018 sinks/bigquery.yaml:mappings[0].fields[4]: bigquery lands {!r} in dataset:commerce/orders, "
                 "which declares no such column")
        landing = "lands_in: dataset:commerce/orders"
        cases = [
            ({sink: sink_text.replace(landing, "lands_in: dataset:commerce/gone")},
             ["SL-REF-004 sinks/bigquery.yaml:mappings[0].lands_in: dangling reference dataset:commerce/gone"]),
            ({sink: sink_text.replace(landing, "lands_in: event:commerce/order.placed")},
             ["SL-REF-003 sinks/bigquery.yaml:mappings[0].lands_in: expected dataset, got event (event:commerce/order.placed)"]),
            ({sink: sink_text.replace(landing, "lands_in: https://EXAMPLE_ONLY.invalid/")},
             ["SL-REF-002 sinks/bigquery.yaml:mappings[0].lands_in: invalid reference; expected a "
              "<kind>:<namespace>/<name> ID of kind dataset"]),
            # Every target is a column: one the contract removes fails and names the sink.
            ({contract: contract_text.replace(column, "")}, [lands.format("tax_minor")]),
            ({sink: sink_text.replace("[tax_minor, tax_minor]", "[tax_minor, vat_minor]")},
             ["SL-SNK-017 sinks/fixtures/bigquery/order.basic/expected.json: 'vat_minor' is not the value input.json "
              "holds at 'tax_minor', which sinks/bigquery.yaml:mappings[0].fields[4] copies unchanged",
              lands.format("vat_minor")][::-1]),
            # A column matches by its physicalName, then its name.
            ({contract: contract_text.replace("{name: tax_minor,", "{name: tax, physicalName: tax_minor,")}, []),
            ({contract: contract_text.replace("{name: tax_minor,", "{name: tax_minor, physicalName: tax,")},
             [lands.format("tax_minor")]),
            # Without fields the link stands alone.
            ({sink: sink_text[:sink_text.index("    # Event property")] + sink_text[sink_text.index("    payload_schema"):]}, []),
        ]
        for edits, errors in cases:
            with self.subTest(errors):
                for file, text in ((contract, contract_text), (sink, sink_text)):
                    file.write_text(edits.get(file, text))
                found = self.checked()[0]
                self.assertEqual(found, errors)
                self.assertNotIn("EXAMPLE_ONLY", str(found))
        # The index lists the sink under the dataset; the export keeps event mappings out.
        result = cli("index", "--root", str(self.estate), cwd=self.tmp)
        self.assertIn("sinks/bigquery.yaml:mappings[0].lands_in",
                      json.loads(result.stdout)["definitions"]["dataset:commerce/orders"]["referenced_by"])
        self.assertEqual({row["sink"] for row in self.checked()[1]["sinks"]}, {"crm"})

    def test_the_sink_schema_takes_fields_and_lands_in_on_event_mappings(self):
        meta = Draft202012Validator(yaml.safe_load((files("stringline") / "data/meta/sink.meta.schema.yaml").read_text()))
        for name in ("bigquery", "crm", "segment_spec", "posthog"):
            self.assertEqual(list(meta.iter_errors(yaml.safe_load((EXAMPLE / f"sinks/{name}.yaml").read_text()))), [], name)
        profile = yaml.safe_load((EXAMPLE / "sinks/bigquery.yaml").read_text())
        mapping = profile["mappings"][0]

        def refused(changed):
            return bool(list(meta.iter_errors(profile | {"mappings": [changed]})))

        # Only an event mapping lands in a dataset.
        self.assertFalse(refused({key: value for key, value in mapping.items() if key != "fields"}))
        self.assertFalse(refused({key: value for key, value in mapping.items() if key != "lands_in"}))
        self.assertTrue(refused(mapping | {"fields": []}))
        self.assertTrue(refused(mapping | {"fields": [["order_id"]]}))
        self.assertTrue(refused(mapping | {"lands_in": 1}))
        dataset = yaml.safe_load((EXAMPLE / "sinks/crm.yaml").read_text())
        self.assertTrue(list(meta.iter_errors(dataset | {"mappings": [dataset["mappings"][0] | {"lands_in": "dataset:commerce/orders"}]})))

    def test_a_personal_property_lands_in_a_column_labelled_as_high(self):
        self.example()
        event, contract = self.estate / "events/commerce/order.placed.v1.schema.yaml", self.estate / "contracts/commerce/orders.odcs.yaml"
        event_text, contract_text = event.read_text(), contract.read_text()
        source = "customer_id: {type: string, minLength: 1, x-personal-data: indirect}"
        target = ("      - {name: customer_id, logicalType: string, physicalType: STRING, classification: confidential,\n"
                  "         customProperties: [{property: personalData, value: indirect, vendor: acme}]}\n")
        self.assertIn(source, event_text)
        self.assertIn(target, contract_text)

        def lands(label, column):
            return (f"SL-SNK-019 sinks/bigquery.yaml:mappings[0].fields[1]: bigquery lands 'customer_id', labelled {label}, in "
                    f"column 'customer_id' of dataset:commerce/orders, which {column}")

        unlabelled = "is unassessed, without a personalData label"
        cases = [
            # (the property's label, the column's label): none < indirect < direct, and no label is not assessed.
            ("indirect", "indirect", []), ("indirect", "direct", []), ("direct", "direct", []),
            ("direct", "indirect", [lands("direct", "is labelled indirect")]),
            ("direct", "none", [lands("direct", "is labelled none")]),
            ("indirect", "none", [lands("indirect", "is labelled none")]),
            ("indirect", None, [lands("indirect", unlabelled)]), ("direct", None, [lands("direct", unlabelled)]),
            # A property labelled none, or not labelled, lands anywhere.
            ("none", None, []), ("none", "none", []), (None, None, []), (None, "none", []), (None, "direct", []),
        ]
        for label, column, errors in cases:
            with self.subTest(label=label, column=column):
                event.write_text(event_text.replace(source, source.replace(
                    ", x-personal-data: indirect", f", x-personal-data: {label}" if label else "")))
                contract.write_text(contract_text.replace(target, target.replace("value: indirect", f"value: {column}") if column
                                                          else target.replace(",\n         customProperties: [{property: "
                                                                              "personalData, value: indirect, vendor: acme}]", "")))
                self.assertEqual(self.checked()[0], errors)
        # A label a shared definition carries counts, also beside a rule of the property's own.
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "  customer: {type: string, x-personal-data: direct}\n")
        contract.write_text(contract_text)
        for declared in ("customer_id: {$ref: ../_shared.schema.yaml#/$defs/customer}",
                         "customer_id: {$ref: ../_shared.schema.yaml#/$defs/customer, minLength: 1}"):
            with self.subTest(declared):
                event.write_text(event_text.replace(source, declared))
                self.assertEqual(self.checked()[0], [lands("direct", "is labelled indirect")])
        # Without lands_in there is no column to compare; a sink that is off warns.
        sink = self.estate / "sinks/bigquery.yaml"
        text = sink.read_text()
        sink.write_text(text.replace("    lands_in: dataset:commerce/orders\n", ""))
        self.assertEqual(self.checked()[0], [])
        sink.write_text(text.replace("enabled: true", "enabled: false"))
        result = self.check("--json")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual([(d["code"], d["message"]) for d in json.loads(result.stdout) if d["severity"] == "warning"],
                         [("SL-SNK-019", lands("direct", "is labelled indirect").split(": ", 1)[1] +
                           " (a warning while the sink is off, enabled: false)")])

    def reviewed(self, label, base="HEAD"):
        """The errors and warnings of a check with or without the schema-change-reviewed label."""
        result = cli("check", "--root", str(self.estate), "--base", base, "--json",
                     cwd=self.tmp, env={"SCHEMA_CHANGE_REVIEWED": "1" if label else "0"})
        found = json.loads(result.stdout)
        return ([f"{d['code']} {d['file']}" + (f": {d['path']}" if d["path"] else "") + f": {d['message']}"
                 for d in found if d["severity"] == "error"], [d for d in found if d["severity"] == "warning"])

    def test_column_label_review_compares_assessed_top_level_columns_by_name(self):
        name = "contracts/shop/orders.odcs.yaml"
        contract = self.estate / name
        contract.parent.mkdir(parents=True, exist_ok=True)
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace('org: ""', "org: acme"))
        (self.estate / "CODEOWNERS").write_text("* @acme/core\n")

        def write(columns):
            contract.write_text(yaml.safe_dump({"apiVersion": "v3.2.0", "kind": "DataContract", "version": "1.0.0",
                                                "domain": "shop", "name": "orders", "id": "dataset:shop/orders",
                                                "schema": [{"name": "orders", "properties": columns}]}))

        def column(name, label=None):
            field = {"name": name}
            if label:
                field["customProperties"] = [{"property": "personalData", "value": label}]
            return field

        write([column("raised", "none"), column("removed", "direct"), column("added"), column("lowered", "direct"),
               column("old", "direct"), {"name": "nested", "items": column("item", "direct")}])
        assessed = commit(self.estate)
        write([column("lowered", "indirect"), column("removed"), column("raised", "indirect"), column("added", "none"),
               column("renamed", "none"), {"name": "nested", "items": column("item", "none")}])
        lowered_label = (f"SL-EVO-010 {name}: schema[0].properties[0]: lowered personalData "
                         "(direct -> indirect) requires schema-change-reviewed")
        self.assertEqual(self.reviewed(False), ([
            lowered_label,
            f"SL-EVO-011 {name}: schema[0].properties[1]: removed personalData (direct), which requires schema-change-reviewed",
        ], []))
        self.assertEqual(self.reviewed(True), ([], []))
        commit(self.estate)
        write([column("lowered", "indirect"), column("removed", "none"), column("raised", "indirect"),
               column("added", "none"), column("renamed", "none"), {"name": "nested", "items": column("item", "none")}])
        commit(self.estate)
        # A PR containing both commits still sees the assessed base. Once the removal is accepted
        # and becomes the base, assessing the column again is allowed.
        self.assertEqual(self.reviewed(False, assessed), ([
            lowered_label,
            f"SL-EVO-010 {name}: schema[0].properties[1]: lowered personalData (direct -> none) requires schema-change-reviewed",
        ], []))
        self.assertEqual(self.reviewed(False, "HEAD^"), ([], []))

    def test_column_label_review_reports_an_unreadable_base_contract(self):
        self.example()
        base = commit(self.estate)
        name = "contracts/commerce/orders.odcs.yaml"
        real = checker.git

        def git_show(*args, **kwargs):
            if args == ("show", f"{base}:./{name}"):
                raise subprocess.CalledProcessError(128, ["git", *args])
            return real(*args, **kwargs)

        with contextlib.chdir(self.estate), mock.patch.object(checker, "git", git_show):
            errors = [(d.code, d.file) for d in check(checker.Estate(Path.cwd()), base)[0] if d.severity == "error"]
        self.assertEqual(errors, [("SL-READ-004", f"{name} (merge-base)")])

    def test_column_label_review_ignores_invalid_base_contracts(self):
        name = "contracts/shop/orders.odcs.yaml"
        contract = self.estate / name
        contract.parent.mkdir(parents=True, exist_ok=True)
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace('org: ""', "org: acme"))
        (self.estate / "CODEOWNERS").write_text("* @acme/core\n")
        fixed = yaml.safe_dump({
            "apiVersion": "v3.2.0", "kind": "DataContract", "version": "1.0.0",
            "domain": "shop", "name": "orders", "id": "dataset:shop/orders",
            "schema": [{"name": "orders", "properties": [
                {"name": "customer_id", "customProperties": [{"property": "personalData", "value": "indirect"}]}
            ]}],
        })
        cases = [
            # Repeated personalData at the merge base is invalid/unassessed, so fixing it is no downgrade.
            yaml.safe_dump({
                "domain": "shop", "name": "orders", "id": "dataset:shop/orders",
                "schema": [{"name": "orders", "properties": [
                    {"name": "customer_id", "customProperties": [
                        {"property": "personalData", "value": "direct"},
                        {"property": "personalData", "value": "none"},
                    ]}
                ]}],
            }),
            # Malformed YAML at the merge base skips historical column comparison instead of failing the run.
            "schema: [\n",
        ]
        for broken in cases:
            with self.subTest(broken=broken[:16]):
                contract.write_text(broken)
                commit(self.estate)
                contract.write_text(fixed)
                self.assertEqual(self.reviewed(False), ([], []))

    def test_a_payload_schema_change_needs_the_review_label(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        schema, shared = self.estate / name, self.estate / "events/_shared.schema.yaml"
        # The payload schema takes one definition from a shared file, which no event uses.
        shared.write_text(shared.read_text() + "  status: {type: string, enum: [placed], x-personal-data: indirect}\n")
        # It also takes a number where the loader sends integers, and an optional key the fixture lacks.
        schema.write_text(schema.read_text().replace("status: {const: placed}", "status: {$ref: ../../events/_shared.schema.yaml#/$defs/status}")
                          .replace("shipping_minor: {type: integer,", "shipping_minor: {type: number,") + "  channel: {type: string}\n")
        self.assertEqual(self.checked()[0], [])
        commit(self.estate)
        text, shared_text = schema.read_text(), shared.read_text()
        needs = "; a payload schema change requires schema-change-reviewed"
        net = "net_minor: {type: integer, minimum: 0}"
        self.assertIn(net, text)
        cases = [
            # Loosening and breaking alike: each change the comparison reports needs the label.
            ({schema: text.replace(net, "net_minor: {type: integer}")}, [f"/properties/net_minor: removed minimum{needs}"]),
            ({schema: text.replace(net, "net_minor: {type: number, minimum: 0}")},
             [f'/properties/net_minor: widened type ("integer" -> "number"){needs}']),
            ({schema: text.replace("shipping_minor: {type: number,", "shipping_minor: {type: integer,")},
             [f"/properties/shipping_minor: changed or narrowed type{needs}"]),
            ({schema: text.replace(net, "net_minor: {type: integer, minimum: 1}")},
             [f"/properties/net_minor: tightened minimum (0 -> 1){needs}"]),
            ({schema: text.replace("  channel: {type: string}\n", "")}, [f"removed property channel{needs}"]),
            ({schema: text.replace("required: [order_id,", "required: [")}, [f"no longer required: order_id{needs}"]),
            ({schema: text.replace("additionalProperties: false", "additionalProperties: true")},
             [f"/additionalProperties: loosened from false{needs}"]),
            ({schema: text.replace("'^[A-Z]{3}$'", "'^[A-Z]{3,4}$'")},
             [f"/properties/currency: changed pattern; compatibility is not established{needs}"]),
            # A shared definition the schema inlines is part of it.
            ({shared: shared_text.replace("enum: [placed]", "enum: [placed, paid]")}, [f"/properties/status: added enum values{needs}"]),
            ({shared: shared_text.replace("x-personal-data: indirect", "x-personal-data: none")},
             [f"/properties/status: lowered x-personal-data (indirect -> none){needs}"]),
            ({shared: shared_text.replace("x-personal-data: indirect", "x-personal-data: direct")}, []),
            # Annotations pass, as in the event comparison: descriptions, titles, examples, defaults and x- keywords.
            ({schema: text.replace(net, "net_minor: {type: integer, minimum: 0, description: Net, title: Net, examples: [1], "
                                        "default: 0, x-unit: minor}")}, []),
            # Any other change needs the label, also one the comparison does not report: a closed object gains an
            # optional property, or a keyword is written another way.
            ({schema: text + "  device: {type: string}\n"}, [f"changed in more than descriptions and other annotations{needs}"]),
            ({schema: text.replace("required: [order_id, customer_id,", "required: [customer_id, order_id,")},
             [f"changed in more than descriptions and other annotations{needs}"]),
            # Beside a change the comparison reports, its messages stand alone.
            ({schema: text.replace(net, "net_minor: {type: integer}") + "  device: {type: string}\n"},
             [f"/properties/net_minor: removed minimum{needs}"]),
        ]
        for edits, changes in cases:
            with self.subTest(changes):
                for file, original in ((schema, text), (shared, shared_text)):
                    file.write_text(edits.get(file, original))
                self.assertEqual(self.reviewed(False)[0], [f"SL-EVO-007 {name}: {change}" for change in changes])
                self.assertEqual(self.reviewed(True), ([], []))
        shared.write_text(shared_text)
        # A sink that is off warns; a mapping of a dataset is held to the same rule.
        schema.write_text(text.replace(net, "net_minor: {type: integer}"))
        sink = self.estate / "sinks/bigquery.yaml"
        sink_text = sink.read_text()
        sink.write_text(sink_text.replace("enabled: true", "enabled: false"))
        errors, warnings = self.reviewed(False)
        self.assertEqual((errors, [(d["code"], d["file"], d["path"], d["message"]) for d in warnings]), ([], [
            ("SL-EVO-007", name, "/properties/net_minor", f"removed minimum{needs} (a warning while the sink is off, enabled: false)")]))
        sink.write_text(sink_text)
        schema.write_text(text)
        crm = self.estate / "sinks/schemas/crm.order.schema.yaml"
        crm.write_text(crm.read_text().replace("amount: {type: number, minimum: 0}", "amount: {type: number}"))
        self.assertEqual(self.reviewed(False)[0], [f"SL-EVO-007 sinks/schemas/crm.order.schema.yaml: /properties/amount: removed minimum{needs}"])
        self.assertEqual(self.reviewed(True)[0], [])

    def test_a_reviewed_sink_repair_requires_readable_git_blobs(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        shared = "events/_shared/old.schema.yaml"
        sink, schema = self.estate / "sinks/bigquery.yaml", self.estate / name
        enabled, current = sink.read_text(), schema.read_text()
        sink.write_text(enabled.replace("enabled: true", "enabled: false"))
        (self.estate / shared).parent.mkdir(exist_ok=True)
        (self.estate / shared).write_text("type: object\n")
        schema.write_text("$ref: ../../events/_shared/old.schema.yaml\n")
        base = commit(self.estate)
        schema.write_text(current)
        sink.write_text(enabled)
        real = checker.git
        for missing in (name, shared):
            with self.subTest(missing=missing):
                def fail_blob(*args, **kwargs):
                    if args == ("show", f"{base}:./{missing}"):
                        raise subprocess.CalledProcessError(128, ["git", *args], stderr="unreadable blob")
                    return real(*args, **kwargs)

                with contextlib.chdir(self.estate), mock.patch.object(checker, "git", fail_blob):
                    found = check(checker.Estate(Path.cwd()), base, reviewed=True)[0]
                self.assertEqual([(d.code, d.file) for d in found if d.severity == "error"],
                                 [("SL-READ-004", f"{missing} (merge-base)")])
                self.assertFalse(any(d.code == "SL-EVO-007" for d in found))

    def test_turning_a_sink_on_needs_the_review_label(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        sink, schema = self.estate / "sinks/bigquery.yaml", self.estate / name
        on, text = sink.read_text(), schema.read_text()
        off = on.replace("enabled: true", "enabled: false")
        self.assertNotEqual(off, on)
        sink.write_text(off)
        commit(self.estate)
        turned = ("SL-EVO-008 sinks/bigquery.yaml: enabled: was off at the merge base (enabled: false); turning a sink on "
                  "requires schema-change-reviewed")
        changed = text.replace("net_minor: {type: integer, minimum: 0}", "net_minor: {type: integer}")
        self.assertNotEqual(changed, text)
        # While it stays off, a payload schema change is a warning.
        self.assertEqual(self.reviewed(False), ([], []))
        schema.write_text(changed)
        errors, warnings = self.reviewed(False)
        self.assertEqual((errors, [(d["code"], d["file"]) for d in warnings]), ([], [("SL-EVO-007", name)]))
        # Turned on, it needs the label, with or without a change of its own in the same step.
        sink.write_text(on)
        self.assertEqual(sorted(self.reviewed(False)[0]), sorted([
            turned, f"SL-EVO-007 {name}: /properties/net_minor: removed minimum; a payload schema change requires "
            "schema-change-reviewed"]))
        schema.write_text(text)
        self.assertEqual(self.reviewed(False)[0], [turned])
        self.assertEqual(self.reviewed(True), ([], []))
        # The two steps apart: the change merged while the sink was off, then the sink turned on.
        sink.write_text(off)
        schema.write_text(changed)
        commit(self.estate, "changed while off")
        sink.write_text(on)
        self.assertEqual(self.reviewed(False)[0], [turned])
        # A sink that was on needs none, whether it stays on or goes off.
        commit(self.estate, "on")
        self.assertEqual(self.reviewed(False), ([], []))
        sink.write_text(off)
        self.assertEqual(self.reviewed(False), ([], []))

    def test_a_mapping_may_not_swap_or_drop_its_payload_schema_unreviewed(self):
        self.example()
        commit(self.estate)
        name = "sinks/schemas/bigquery.order.schema.yaml"
        sink, schema = self.estate / "sinks/bigquery.yaml", self.estate / name
        sink_text, text = sink.read_text(), schema.read_text()
        needs = "a payload schema change requires schema-change-reviewed"
        swapped = f"SL-EVO-007 sinks/bigquery.yaml: mappings[0].payload_schema: names another payload schema than at the merge base; {needs}"
        removed = f"SL-EVO-007 {name}: removed payload schema, which a sink mapping named at the merge base; {needs}"
        # The same mapping names a new file, which no comparison with the merge base would see.
        other = self.estate / "sinks/schemas/bigquery.order_v2.schema.yaml"
        other.write_text(text.replace("net_minor: {type: integer, minimum: 0}", "net_minor: {type: integer}"))
        self.assertNotEqual(other.read_text(), text)
        sink.write_text(sink_text.replace("bigquery.order.schema.yaml", "bigquery.order_v2.schema.yaml"))
        self.assertEqual(self.reviewed(False)[0], [swapped])
        self.assertEqual(self.reviewed(True), ([], []))
        # The old file gone too: both are named.
        schema.unlink()
        self.assertEqual(self.reviewed(False)[0], [swapped, removed])
        self.assertEqual(self.reviewed(True), ([], []))
        # A mapping, or its whole sink, removed with its schema.
        other.unlink()
        bare = sink_text[:sink_text.index("mappings:")].replace("name_transform: explicit", "name_transform: identity")
        for sinks in ({sink: bare}, {}):
            with self.subTest(sinks):
                sink.unlink(missing_ok=True)
                for file, profile in sinks.items():
                    file.write_text(profile)
                self.assertEqual(self.reviewed(False)[0], [removed])
                self.assertEqual(self.reviewed(True), ([], []))
        # Removed from a sink that is off, it warns.
        sink.write_text(bare.replace("enabled: true", "enabled: false"))
        errors, warnings = self.reviewed(False)
        self.assertEqual((errors, [(d["code"], d["file"]) for d in warnings]), ([], [("SL-EVO-007", name)]))
        # A new mapping and a new schema have nothing to compare with.
        sink.write_text(sink_text)
        schema.write_text(text)
        input_file, expected_file = self.warehouse("[[order_id, order_id]]")
        expected_file.write_text('{"order_id": "order-100"}')
        self.assertEqual(self.reviewed(False), ([], []))

    def test_a_mapping_of_a_draft_major_changes_its_payload_schema_freely(self):
        self.example()
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("  status: active\n", "  status: draft\n"))
        commit(self.estate)
        name = "sinks/schemas/bigquery.order.schema.yaml"
        schema, sink = self.estate / name, self.estate / "sinks/bigquery.yaml"
        text, sink_text = schema.read_text(), sink.read_text()
        changed = text.replace("net_minor: {type: integer, minimum: 0}", "net_minor: {type: integer}")
        self.assertNotEqual(changed, text)
        # Draft at the merge base: the schema may change, be swapped or go, also as the same change publishes the major.
        for status in ("draft", "active"):
            with self.subTest(status):
                event.write_text(event.read_text().replace("  status: draft\n", f"  status: {status}\n"))
                schema.write_text(changed)
                self.assertEqual(self.reviewed(False), ([], []))
                other = self.estate / "sinks/schemas/bigquery.order_v2.schema.yaml"
                schema.rename(other)
                sink.write_text(sink_text.replace("bigquery.order.schema.yaml", "bigquery.order_v2.schema.yaml"))
                self.assertEqual(self.reviewed(False), ([], []))
                other.rename(schema)
                schema.write_text(text)
                sink.write_text(sink_text)
        # A schema it shares with a mapping of a dataset is still compared.
        crm = self.estate / "sinks/crm.yaml"
        crm.write_text(crm.read_text().replace("crm.order.schema.yaml", "bigquery.order.schema.yaml"))
        (self.estate / "sinks/fixtures/crm/order.basic/expected.json").write_text(
            (self.estate / "sinks/fixtures/bigquery/order.basic/expected.json").read_text())
        commit(self.estate, "published")
        schema.write_text(changed)
        self.assertEqual(self.reviewed(False)[0], [
            f"SL-EVO-007 {name}: /properties/net_minor: removed minimum; a payload schema change requires schema-change-reviewed"])

    def test_the_strongest_label_a_property_carries_counts(self):
        self.example()
        event, shared = self.estate / "events/commerce/order.placed.v1.schema.yaml", self.estate / "events/_shared.schema.yaml"
        sink = self.estate / "sinks/bigquery.yaml"
        event_text, sink_text = event.read_text(), sink.read_text()
        source = "customer_id: {type: string, minLength: 1, x-personal-data: indirect}"
        self.assertIn(source, event_text)
        shared.write_text(shared.read_text() + "  customer: {type: string, x-personal-data: direct}\n"
                          "  visitor: {type: string, x-personal-data: none}\n")
        customer, visitor = ("$ref: ../_shared.schema.yaml#/$defs/" + name for name in ("customer", "visitor"))
        lands = ("SL-SNK-019 sinks/bigquery.yaml:mappings[0].fields[1]: bigquery lands {!r}, labelled direct, in column "
                 "'customer_id' of dataset:commerce/orders, which is labelled indirect")
        cases = [
            # A label beside a $ref does not lower the one its definition carries, with or without a rule beside it.
            (f"{{{customer}, x-personal-data: none}}", True),
            (f"{{{customer}, x-personal-data: indirect}}", True),
            (f"{{{customer}, x-personal-data: none, minLength: 1}}", True),
            # It may raise it.
            (f"{{{visitor}, x-personal-data: direct}}", True),
            (f"{{{visitor}, x-personal-data: direct, minLength: 1}}", True),
            (f"{{{visitor}, x-personal-data: indirect}}", False),
            (f"{{{visitor}}}", False),
            # Among the branches of anyOf and oneOf the highest label counts: a value may be any of them.
            ("{anyOf: [{type: 'null', x-personal-data: none}, {type: string, x-personal-data: direct}]}", True),
            (f"{{oneOf: [{{type: 'null'}}, {{{customer}, x-personal-data: none}}]}}", True),
            ("{oneOf: [{type: 'null', x-personal-data: indirect}, {type: string}]}", False),
        ]
        for declared, fails in cases:
            with self.subTest(declared):
                event.write_text(event_text.replace(source, "customer_id: " + declared))
                self.assertEqual(self.checked()[0], [lands.format("customer_id")] if fails else [])
        # A pointer reaches the label of a nested property the same way.
        event.write_text(event_text.replace(source, source + "\n  buyer: {type: object, properties: {id: {" + customer +
                                            ", x-personal-data: none}}}"))
        sink.write_text(sink_text.replace("[customer_id, customer_id]", "[/buyer/id, customer_id]"))
        self.assertEqual(self.checked()[0], [lands.format("/buyer/id")])
        # resolved() itself still merges an inert keyword beside a $ref, the property's own label winning: exports,
        # locks and the event comparison read that schema.
        sink.write_text(sink_text)
        event.write_text(event_text.replace(source, f"customer_id: {{{customer}, x-personal-data: none}}"))
        with contextlib.chdir(self.estate):
            merged = resolved(Path("events/commerce/order.placed.v1.schema.yaml"), Path.read_text, Path.cwd())
        self.assertEqual(merged["properties"]["customer_id"], {"type": "string", "x-personal-data": "none"})

    def found(self, **env):
        """(code, file, path, message) of each error and warning of a check, none of which may quote the marker."""
        env = {"SCHEMA_CHANGE_REVIEWED": "0"} | env
        text = cli("check", "--root", str(self.estate), cwd=self.tmp, env=env)
        result = cli("check", "--root", str(self.estate), "--json", cwd=self.tmp, env=env)
        self.assertNotIn("EXAMPLE_ONLY", text.stdout + text.stderr + result.stdout + result.stderr)
        return [(d["code"], d["file"], d["path"], d["message"]) for d in json.loads(result.stdout) if d["severity"] != "note"]

    def test_a_sink_diagnostic_quotes_plain_names_only(self):
        self.example()
        with (self.estate / "stringline.yaml").open("a") as manifest:
            manifest.write("property_names: any\n")
        url = "https://EXAMPLE_ONLY.invalid/?token=1"
        input_file, expected_file = self.warehouse("[[order_id, order_id]]", f'  "{url}": {{type: string, x-personal-data: direct}}\n')
        sink, at = self.estate / "sinks/warehouse.yaml", "sinks/warehouse.yaml"
        text, event = sink.read_text(), json.loads(input_file.read_text())
        expected = "sinks/fixtures/warehouse/order.basic/expected.json"
        copies = f"which {at}:mappings[0].fields[{{}}] copies unchanged"
        unchecked = "no fixture pair of this mapping holds {} in input.json, so the copy is not checked"
        cases = [
            # (the fields, input.json, expected.json, what the check finds): a name outside the grammar is not printed;
            # the mapping and the index of the pair tell which it is.
            (f'[["{url}/gone", order_id]]', event, {},
             [("SL-SNK-015", at, "mappings[0].fields[0]", "copies a property, which event:commerce/order.placed v1 does not declare"),
              ("SL-SNK-020", at, "mappings[0].fields[0]", unchecked.format("the source of this pair"))]),
            (f'[[order_id, "{url}"], [currency, "{url}"]]', event, {url: "order-100"},
             [("SL-SNK-016", at, "mappings[0].fields[1]", "copies a second property to a target another pair has"),
              ("SL-SNK-017", expected, None, f"the target is not the value input.json holds at 'currency', {copies.format(1)}")]),
            (f'[[order_id, "{url}"], [order_id, "{url}"]]', event, {url: "order-100"},
             [("SL-READ-005", at, "mappings[0].fields[1]", "repeats mappings[0].fields[0]")]),
            (f'[[order_id, "{url}"]]', event, {"order_id": "order-100"},
             [("SL-SNK-017", expected, None, f"the target is not the value input.json holds at 'order_id', {copies.format(0)}")]),
            (f'[[order_id, order_id], ["{url}", note]]', event | {url: "x"}, {"order_id": "order-100", "note": "y"},
             [("SL-SNK-017", expected, None, f"'note' is not the value input.json holds at the source, {copies.format(1)}")]),
            (f'[[order_id, order_id], ["{url}", note]]', event, {"order_id": "order-100"},
             [("SL-SNK-020", at, "mappings[0].fields[1]", unchecked.format("the source of this pair"))]),
            # A name inside it is printed as before.
            ('[[order_id, order_id], [/gone/deeper, note]]', event, {"order_id": "order-100"},
             [("SL-SNK-015", at, "mappings[0].fields[1]", "copies '/gone/deeper', which event:commerce/order.placed v1 does not declare"),
              ("SL-SNK-020", at, "mappings[0].fields[1]", unchecked.format("'/gone/deeper'"))]),
        ]
        for fields, sent, row, findings in cases:
            with self.subTest(fields):
                sink.write_text(text.replace("fields: [[order_id, order_id]]", f"fields: {fields}"))
                input_file.write_text(json.dumps(sent))
                expected_file.write_text(json.dumps(row))
                self.assertEqual(self.found(), findings)
        # The chain and the column check name the pair too.
        (self.estate / "sinks/warehouse.yaml").unlink()
        sink = self.estate / "sinks/bigquery.yaml"
        text = sink.read_text()
        for pair, finding in (
                (f'["{url}", customer_id]', ("SL-SNK-019", "bigquery lands the source of this pair, labelled direct, in column "
                                             "'customer_id' of dataset:commerce/orders, which is labelled indirect")),
                (f'[customer_id, "{url}"]', ("SL-SNK-018", "bigquery lands the target of this pair in dataset:commerce/orders, "
                                             "which declares no such column"))):
            with self.subTest(pair):
                sink.write_text(text.replace("[customer_id, customer_id]", pair))
                self.assertIn((finding[0], "sinks/bigquery.yaml", "mappings[0].fields[1]", finding[1]), self.found())
        # A column whose name is outside the grammar is told by its pair.
        contract = self.estate / "contracts/commerce/orders.odcs.yaml"
        column = "      - {name: tax_minor, logicalType: integer, physicalType: INT64, required: true,\n"
        self.assertIn(column, contract.read_text())
        contract.write_text(contract.read_text().replace(
            column, f'      - {{name: "{url}", logicalType: string, physicalType: STRING,\n'
            "         customProperties: [{property: personalData, value: none, vendor: acme}]}\n" + column))
        sink.write_text(text.replace("[customer_id, customer_id]", f'[customer_id, "{url}"]'))
        self.assertIn(("SL-SNK-019", "sinks/bigquery.yaml", "mappings[0].fields[1]", "bigquery lands 'customer_id', labelled indirect, "
                       "in its column of dataset:commerce/orders, which is labelled none"), self.found())

    def test_a_payload_schema_change_quotes_plain_names_only(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        schema = self.estate / name
        url = "https://EXAMPLE_ONLY.invalid/?token=1"
        text = schema.read_text() + f'  "{url}": {{type: string}}\n  channel: {{type: string}}\n'
        schema.write_text(text)
        commit(self.estate)
        needs = "; a payload schema change requires schema-change-reviewed"
        plainly = ("SL-EVO-007", name, None, f"changed in more than descriptions and other annotations{needs}")
        channel = ("SL-EVO-007", name, None, f"removed property channel{needs}")
        cases = [
            # A change that would quote a key outside the grammar, in its message or its pointer, is told plainly; the
            # key may be one only the merge base has.
            (text.replace(f'  "{url}": {{type: string}}\n', ""), [plainly]),
            (text.replace(f'"{url}": {{type: string}}', f'"{url}": {{type: integer}}'), [plainly]),
            (text.replace(f'"{url}": {{type: string}}', f'"{url}/now": {{type: string}}'), [plainly]),
            # The other changes of the same file keep their detail.
            (text.replace(f'  "{url}": {{type: string}}\n  channel: {{type: string}}\n', ""), [channel, plainly]),
            (text.replace("  channel: {type: string}\n", ""), [channel]),
        ]
        for changed, findings in cases:
            with self.subTest(findings):
                self.assertNotEqual(changed, text)
                schema.write_text(changed)
                self.assertEqual(self.found(), findings)
                self.assertEqual(self.found(SCHEMA_CHANGE_REVIEWED="1"), [])

    def test_payload_schema_change_hides_a_quoted_keyword_but_keeps_message_punctuation(self):
        self.example()
        name = "sinks/schemas/crm.order.schema.yaml"
        schema = self.estate / name
        data = yaml.safe_load(schema.read_text())
        extra = data["properties"]["extra"] = {"type": "object", ":": 1}
        schema.write_text(yaml.safe_dump(data))
        commit(self.estate)

        extra["required"] = ["detail"]
        needs = "; a payload schema change requires schema-change-reviewed"
        located = ("SL-EVO-007", name, "/properties/extra", f"new required properties: detail{needs}")
        hidden = ("SL-EVO-007", name, None, f"changed in more than descriptions and other annotations{needs}")
        for value, findings in [(1, [located]), (2, [located, hidden])]:
            with self.subTest(value=value):
                extra[":"] = value
                schema.write_text(yaml.safe_dump(data))
                self.assertEqual(self.found(), findings)

    def test_a_symbolic_link_under_sinks_is_refused(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        sink, schema = self.estate / "sinks/bigquery.yaml", self.estate / name
        text = schema.read_text()

        def link(path):
            return f"SL-SNK-021 {path}: is a symbolic link; put the file or folder itself under sinks/"

        def notes():
            result = cli("check", "--root", str(self.estate), "--json", cwd=self.tmp, env={"SCHEMA_CHANGE_REVIEWED": "0"})
            return [(d["file"], d["message"]) for d in json.loads(result.stdout) if d["code"] == "SL-SNK-021" and d["severity"] == "note"]

        was = "was a symbolic link at the merge base; what it led to is not compared"
        # A payload schema that is a link to a file beside it, unchanged since the merge base: the link is refused
        # and nothing is read for it at the merge base, where it is the text of a link.
        target = schema.with_name("order.schema.yaml")
        schema.rename(target)
        schema.symlink_to("order.schema.yaml")
        self.assertEqual(self.checked()[0], [link(name)])
        commit(self.estate)
        self.assertEqual(self.reviewed(False)[0], [link(name)])
        self.assertEqual(notes(), [(f"{name} (merge-base)", was)])
        # The file put in its place is new to the comparison, whatever the link led to; the note says so.
        schema.unlink()
        target.unlink()
        schema.write_text(text.replace("net_minor: {type: integer, minimum: 0}", "net_minor: {type: integer}"))
        self.assertEqual(self.reviewed(False), ([], []))
        self.assertEqual(notes(), [(f"{name} (merge-base)", was)])
        self.assertEqual(self.reviewed(True), ([], []))
        commit(self.estate, "a file of its own")
        self.assertEqual(notes(), [])
        # A sink profile that is a link, off at the merge base and on now, and the schemas folder as a link.
        profile = self.estate / "profile.yaml"
        profile.write_text(sink.read_text().replace("enabled: true", "enabled: false"))
        sink.unlink()
        sink.symlink_to("../profile.yaml")
        commit(self.estate, "a linked profile")
        profile.write_text(profile.read_text().replace("enabled: false", "enabled: true"))
        self.assertEqual(self.reviewed(False)[0], [link("sinks/bigquery.yaml")])
        self.assertEqual(self.reviewed(True)[0], [link("sinks/bigquery.yaml")])
        sink.unlink()
        profile.rename(sink)
        commit(self.estate, "a profile of its own")
        (self.estate / "sinks/schemas").rename(self.estate / "schemas")
        (self.estate / "sinks/schemas").symlink_to("../schemas")
        self.assertEqual(self.reviewed(False)[0], [link("sinks/schemas")])

    def test_a_payload_schema_reads_true_and_an_annotation_beside_a_ref_as_written(self):
        self.example()
        name = "sinks/schemas/bigquery.order.schema.yaml"
        schema, shared = self.estate / name, self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "  status: {type: string, enum: [placed]}\n")
        ref = "status: {$ref: ../../events/_shared.schema.yaml#/$defs/status"
        text = schema.read_text().replace("status: {const: placed}", ref + "}") + "  flag: true\n"
        needs = "; a payload schema change requires schema-change-reviewed"
        plainly = [f"SL-EVO-007 {name}: changed in more than descriptions and other annotations{needs}"]
        annotated = ref + ", default: placed, deprecated: false, readOnly: true, description: The loader sets it}"
        cases = [
            # true and {} accept the same and are written differently: beyond annotations, any change needs the label.
            (text, text.replace("flag: true", "flag: {}"), plainly),
            (text.replace("flag: true", "flag: {}"), text, plainly),
            # An annotation beside a $ref asserts nothing, added or removed.
            (text, text.replace(ref + "}", annotated), []),
            (text.replace(ref + "}", annotated), text, []),
            # A rule beside it does.
            (text, text.replace(ref + "}", ref + ", minLength: 1}"),
             [f"SL-EVO-007 {name}: /properties/status: {change}{needs}" for change in (
                 "removed type", "removed enum", "tightened minLength (-inf -> 1)",
                 "changed allOf; compatibility is not established")]),
        ]
        for i, (before, after, errors) in enumerate(cases):
            with self.subTest(i):
                self.assertNotEqual(before, after)
                schema.write_text(before)
                commit(self.estate, f"case {i}")
                schema.write_text(after)
                self.assertEqual(self.reviewed(False)[0], errors)
                self.assertEqual(self.reviewed(True), ([], []))
        # resolved() itself keeps such an annotation apart from the definition, as the event comparison and the locks
        # have it.
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        tax = "tax_minor: {$ref: ../_shared.schema.yaml#/$defs/money_minor"
        event.write_text(event.read_text().replace(tax + "}", tax + ", default: 0}"))
        with contextlib.chdir(self.estate):
            apart = resolved(Path("events/commerce/order.placed.v1.schema.yaml"), Path.read_text, Path.cwd())
        self.assertEqual(apart["properties"]["tax_minor"], {"allOf": [{"type": "integer", "minimum": 0}], "default": 0})

    def test_a_pointer_escapes_only_tilde_and_slash(self):
        self.example()
        with (self.estate / "stringline.yaml").open("a") as manifest:
            manifest.write("property_names: any\n")
        _, expected_file = self.warehouse(
            "[[order_id, order_id]]",
            '  context: {type: object, properties: {"a~b": {type: string}, "a/b": {type: string}}}\n  "c~2": {type: string}\n')
        expected_file.write_text('{"order_id": "order-100"}')
        sink = self.estate / "sinks/warehouse.yaml"
        text = sink.read_text()
        malformed = "SL-READ-005 sinks/warehouse.yaml:mappings[0].fields[1][0]: a JSON Pointer writes ~ as ~0 and / as ~1"
        cases = [("/context/a~2", [malformed]), ("/context/a~", [malformed]), ("/~", [malformed]), ("/context~/a", [malformed]),
                 ("/context/a~0b", []), ("/context/a~1b", []), ("/c~02", []),
                 # A plain name is one name as written, its ~ too.
                 ("c~2", [])]
        for source, errors in cases:
            with self.subTest(source):
                sink.write_text(text.replace("fields: [[order_id, order_id]]", f'fields: [[order_id, order_id], ["{source}", copy]]'))
                self.assertEqual(self.checked()[0], errors)

    def test_a_changed_fields_list_needs_the_review_label(self):
        self.example()
        sink, expected = self.estate / "sinks/bigquery.yaml", self.estate / "sinks/fixtures/bigquery/order.basic/expected.json"
        text, row = sink.read_text(), json.loads(expected.read_text())
        shipping, tax = "      - [shipping_minor, shipping_minor]\n", "      - [tax_minor, tax_minor]\n"
        self.assertIn(tax + shipping, text)
        without = text[:text.index("    fields:")] + text[text.index("    payload_schema"):]
        commit(self.estate)

        def changed(file="sinks/bigquery.yaml"):
            return [f"SL-EVO-009 {file}: mappings[0].fields: lists other pairs than at the merge base; a change in what a "
                    "sink copies requires schema-change-reviewed"]

        cases = [
            # (at the merge base, now, the row the fixture expects, the errors): a pair removed, added or retargeted
            # changes what the destination receives.
            (text, text.replace(shipping, ""), row, changed()),
            (text.replace(shipping, ""), text, row, changed()),
            (text, text.replace("[net_minor, net_minor]", "[net_minor, tax_minor]").replace("[tax_minor, tax_minor]", "[tax_minor, net_minor]"),
             row | {"net_minor": row["tax_minor"], "tax_minor": row["net_minor"]}, changed()),
            # The list removed from a mapping changes what is checked of it.
            (text, without, row, changed()),
            # The same pairs in another order are the same list, and a first list has nothing to compare with.
            (text, text.replace(tax + shipping, shipping + tax), row, []),
            (without, text, row, []),
        ]
        for i, (before, after, payload, errors) in enumerate(cases):
            with self.subTest(i):
                self.assertNotEqual(before, after)
                sink.write_text(before)
                expected.write_text(json.dumps(row))
                git(self.estate, "add", "-A")
                git(self.estate, "commit", "-q", "--allow-empty", "-m", f"case {i}")
                sink.write_text(after)
                expected.write_text(json.dumps(payload))
                self.assertEqual(self.reviewed(False)[0], errors)
                self.assertEqual(self.reviewed(True), ([], []))
        # A sink that is off warns.
        sink.write_text(text)
        commit(self.estate, "all pairs")
        sink.write_text(text.replace(shipping, "").replace("enabled: true", "enabled: false"))
        errors, warnings = self.reviewed(False)
        self.assertEqual((errors, [(d["code"], d["file"], d["path"]) for d in warnings]),
                         ([], [("SL-EVO-009", "sinks/bigquery.yaml", "mappings[0].fields")]))
        sink.write_text(text)
        # A mapping of a dataset is held to the same rule.
        crm = self.estate / "sinks/crm.yaml"
        crm_text = crm.read_text()
        crm.write_text(crm_text.replace("      - [currency, columns.currency]\n", ""))
        self.assertNotEqual(crm.read_text(), crm_text)
        self.assertEqual(self.reviewed(False)[0], changed("sinks/crm.yaml"))
        self.assertEqual(self.reviewed(True), ([], []))
        crm.write_text(crm_text)
        # A mapping of a major that was draft at the merge base changes its list freely.
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("  status: active\n", "  status: draft\n"))
        commit(self.estate, "draft")
        sink.write_text(text.replace(shipping, ""))
        self.assertEqual(self.reviewed(False), ([], []))

    def test_two_datasets_may_not_declare_one_address(self):
        self.example()
        returns = self.estate / "contracts/commerce/returns.odcs.yaml"
        returns.write_text((self.estate / "contracts/commerce/orders.odcs.yaml").read_text()
                           .replace("id: dataset:commerce/orders", "id: dataset:commerce/returns")
                           .replace("name: orders\n", "name: returns\n", 1))
        self.assertEqual(self.checked()[0], ["SL-CON-003 contracts/commerce/returns.odcs.yaml: address "
                                             "bigquery:acme-prod.commerce.orders is also declared by dataset:commerce/orders"])
        # The table's physicalName, or else its name, completes the address.
        returns.write_text(returns.read_text().replace("    physicalName: orders\n", "").replace("- name: orders", "- name: returns"))
        found, exported = self.checked()
        self.assertEqual(found, [])
        self.assertEqual(exported["definitions"]["dataset:commerce/returns"]["address"], ["bigquery:acme-prod.commerce.returns"])

    def test_a_dataset_only_profile_maps_no_events(self):
        self.example()
        sink = self.estate / "sinks/crm.yaml"
        text = sink.read_text()
        meta = Draft202012Validator(yaml.safe_load((files("stringline") / "data/meta/sink.meta.schema.yaml").read_text()))
        for profile in (text, text + "events: []\n"):
            with self.subTest(profile):
                self.assertEqual(list(meta.iter_errors(yaml.safe_load(profile))), [])
                sink.write_text(profile)
                self.assertEqual(self.checked()[0], [])
        # An explicit name_transform would need a name for every event it selected.
        sink.write_text(text.replace("enabled: true\n", "enabled: true\nname_transform: explicit\n"))
        self.assertEqual(self.checked()[0], [])
        sink.write_text(text.replace("enabled: true\n", "enabled: true\nname_transform: explicit\nevents: all\n"))
        self.assertEqual(self.checked()[0], ["SL-SNK-009 sinks/crm.yaml: explicit name required for event:commerce/order.placed"])
        # A profile that maps events names them, so it needs name_transform.
        mixed = text + ("  - {event: event:commerce/order.placed, major: 1, name: order_placed,\n"
                        "     payload_schema: sinks/schemas/crm.order.schema.yaml, fixtures: [sinks/fixtures/crm/order.basic]}\n")
        for profile in (text + "events: all\n", mixed, "sink: crm\nenabled: true\n"):
            with self.subTest(profile):
                self.assertEqual([error.message for error in meta.iter_errors(yaml.safe_load(profile))],
                                 ["'name_transform' is a required property"])
        # A mapping reads an event major or a dataset, never both.
        mapping = yaml.safe_load(text)["mappings"][0]
        for extra in ({"event": "event:commerce/order.placed", "major": 1}, {"major": 1}):
            with self.subTest(extra):
                self.assertNotEqual(list(meta.iter_errors({"sink": "crm", "enabled": True, "mappings": [mapping | extra]})), [])

    def test_the_export_holds_enabled_sinks_and_is_byte_stable(self):
        self.example()
        contract, sink = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/crm.yaml"
        found, exported = self.checked()
        self.assertEqual(found, [])
        self.assertEqual(sorted(exported), ["definitions", "org", "sinks", "stringline"])
        # Components, datasets, groups and events; an event per major, without its schema.
        self.assertEqual(sorted(exported["definitions"]), [
            "component:commerce/checkout", "dataset:commerce/orders", "event:commerce/order.placed",
            "group:default/analytics", "group:default/commerce", "group:default/privacy"])
        self.assertEqual(exported["definitions"]["event:commerce/order.placed"], {"majors": {"1": {
            "file": "events/commerce/order.placed.v1.schema.yaml", "title": "commerce.order.placed",
            "owner": "group:default/commerce", "producer": "component:commerce/checkout", "status": "active"}}})
        self.assertEqual(exported["definitions"]["component:commerce/checkout"],
                         {"file": "services/commerce.checkout/catalog-info.yaml", "owner": "group:default/commerce",
                          "status": "production"})
        self.assertEqual([(row["sink"], row["name"]) for row in exported["sinks"]], [("crm", "order")])
        first = dumps(exported).encode()
        # Declaration order, key order at any depth, file order and a second run change nothing.
        doc = yaml.safe_load(contract.read_text())
        doc["schema"][0]["properties"] = [dict(reversed(column.items())) for column in reversed(doc["schema"][0]["properties"])]
        doc["servers"].append(doc["servers"][0] | {"server": "replica", "environment": "dev"})
        contract.write_text(yaml.safe_dump(dict(reversed(doc.items())), sort_keys=False))
        profile = yaml.safe_load(sink.read_text())
        profile["mappings"][0]["fields"].reverse()
        sink.write_text(yaml.safe_dump(profile))
        found, exported = self.checked()
        self.assertEqual((found, dumps(exported).encode()), ([], first))
        self.assertEqual(dumps(self.checked()[1]).encode(), first)
        # A disabled profile is absent.
        sink.write_text(sink.read_text().replace("enabled: true", "enabled: false"))
        self.assertEqual(self.checked()[1]["sinks"], [])

    def test_sink_name_findings_name_the_events_and_not_the_names(self):
        self.example()
        source = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        (self.estate / "events/commerce/order.paid.v1.schema.yaml").write_text(
            source.replace("order.placed", "order.paid").replace("/order.placed/", "/order.paid/"))
        mapping = ('  - {{event: event:commerce/order.{}, major: 1, name: "https://EXAMPLE_ONLY.invalid/", '
                   "fixtures: [sinks/fixtures/ga4/none],\n"
                   "     payload_schema: sinks/schemas/segment_spec.order_completed.schema.yaml}}\n")
        posthog, ga4 = self.estate / "sinks/posthog.yaml", self.estate / "sinks/ga4.yaml"
        # A name_transform or a mapped name may hold any text, such as a URL; on or off, the findings name the events.
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled):
                posthog.write_text(f"sink: posthog\nenabled: {enabled}\nevents: all\nconstraints: {{max_name: 5}}\n"
                                   "name_transform: prefix:https://EXAMPLE_ONLY.invalid/\n")
                ga4.write_text(f"sink: ga4\nenabled: {enabled}\nname_transform: identity\nmappings:\n"
                               + mapping.format("placed") + mapping.format("paid"))
                result = self.check("--json")
                self.assertEqual(sorted((d["code"], d["file"], d["message"].split(" (a warning")[0])
                                        for d in json.loads(result.stdout) if d["code"] in ("SL-SNK-010", "SL-SNK-011")), [
                    ("SL-SNK-010", "sinks/posthog.yaml",
                     "the name event:commerce/order.paid maps to has 48 characters, over max_name 5"),
                    ("SL-SNK-010", "sinks/posthog.yaml",
                     "the name event:commerce/order.placed maps to has 50 characters, over max_name 5"),
                    ("SL-SNK-011", "sinks/ga4.yaml",
                     "sink name collision: event:commerce/order.paid and event:commerce/order.placed map to the same name")])
                self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr + self.check().stderr)

    def test_a_shared_file_keeps_its_severity_where_a_sink_that_is_off_reads_it(self):
        self.example()
        sinks = self.estate / "sinks"
        crm = (sinks / "crm.yaml").read_text().replace("crm.order.schema.yaml", "shared_bad.schema.yaml")
        (sinks / "crm.yaml").unlink()
        bad = sinks / "schemas/shared_bad.schema.yaml"
        # A metaschema failure is an error. Reference resolution still follows the consumers.
        for first, second in (("false", "true"), ("true", "false"), ("false", "false")):
            with self.subTest(first=first, second=second):
                for name, enabled in (("a_crm", first), ("z_crm", second)):
                    (sinks / f"{name}.yaml").write_text(crm.replace("sink: crm", f"sink: {name}")
                                                        .replace("enabled: true", f"enabled: {enabled}"))
                for content, expected in (
                    ("type: object\nminProperties: -1\n",
                     ("error", "SL-EVT-002", "/minProperties")),
                    ("$ref: '#/$defs/missing'\n", ("error" if "true" in (first, second) else "warning", "SL-EVT-011", "/$ref")),
                ):
                    bad.write_text(content)
                    result = self.check("--json")
                    self.assertEqual([(d["severity"], d["code"], d["path"]) for d in json.loads(result.stdout)
                                      if d["file"] == str(bad.relative_to(self.estate))], [expected])
        # A broken file in events/_shared/ is reported once, as an error, also where a sink that is off reads it.
        (self.estate / "events/_shared").mkdir()
        (self.estate / "events/_shared/broken.schema.yaml").write_text("a: [\n")
        (sinks / "schemas/shared_bad.schema.yaml").write_text("$ref: ../../events/_shared/broken.schema.yaml\n")
        result = self.check("--json")
        self.assertEqual([(d["severity"], d["code"]) for d in json.loads(result.stdout)
                          if d["file"] == "events/_shared/broken.schema.yaml"], [("error", "SL-READ-001")])

    def test_sink_payload_schema_severity_does_not_depend_on_fixtures(self):
        self.example()
        sinks = self.estate / "sinks"
        profile = sinks / "crm.yaml"
        original = profile.read_text().replace("enabled: true", "enabled: false")
        name = "sinks/schemas/crm.order.schema.yaml"
        schema = self.estate / name
        schema.write_text("$ref: '#/$defs/missing'\n")
        fixture = sinks / "fixtures/crm/order.basic/input.json"
        for variant in ("missing fixture", "malformed fixture", "missing schema", "unreferenced schema"):
            with self.subTest(variant):
                profile.write_text(original)
                expected = [("warning", "SL-EVT-011")]
                if variant == "missing fixture":
                    profile.write_text(original.replace("order.basic", "missing"))
                elif variant == "malformed fixture":
                    fixture.write_text("{bad json")
                elif variant == "missing schema":
                    schema.unlink()
                    expected = [("warning", "SL-READ-004")]
                else:
                    schema.write_text("$ref: '#/$defs/missing'\n")
                    profile.unlink()
                    expected = []
                result = self.check("--json")
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual([(d["severity"], d["code"]) for d in json.loads(result.stdout)
                                  if d["file"] == name], expected)

    def test_sink_mapping_checks_keep_codes_and_disabled_severity(self):
        self.example()
        profile = self.estate / "sinks/crm.yaml"
        original = profile.read_text()
        variants = [
            (original.replace("dataset:commerce/orders", '""'), "SL-READ-005", "mappings[0].dataset"),
            (original.replace("fixtures: [sinks/fixtures/crm/order.basic]", "fixtures: []"), "SL-SNK-005", None),
        ]
        for value, code, path in variants:
            for enabled in (True, False):
                with self.subTest(code=code, enabled=enabled):
                    profile.write_text(value if enabled else value.replace("enabled: true", "enabled: false"))
                    result = self.check("--json")
                    failed = enabled or code == "SL-SNK-005"
                    self.assertEqual(result.returncode, int(failed), result.stdout)
                    self.assertEqual([(d["severity"], d["code"], d["path"]) for d in json.loads(result.stdout)
                                      if d["file"] == "sinks/crm.yaml" and d["severity"] != "note"],
                                     [("error" if failed else "warning", code, path)])

        for enabled in (True, False):
            with self.subTest(enabled=enabled, fixtures="omitted"):
                value = original.replace("    fixtures: [sinks/fixtures/crm/order.basic]\n", "")
                profile.write_text(value if enabled else value.replace("enabled: true", "enabled: false"))
                result = self.check("--json")
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertFalse(any(d["file"] == "sinks/crm.yaml" and d["severity"] != "note"
                                     for d in json.loads(result.stdout)))

    def test_make_keeps_schema_gate_for_disabled_sinks(self):
        self.example()
        sink = self.estate / "sinks/segment_spec.yaml"
        original = sink.read_text().replace("enabled: true", "enabled: false")
        for value in ("0", "1"):
            with self.subTest(major=value):
                sink.write_text(original.replace("major: 1", f"major: {value}"))
                self.assertEqual(self.check().returncode, int(value == "0"))
                result = self.make("check")
                self.assertEqual(result.returncode, 2 if value == "0" else 0, result.stderr)
                if value == "0":
                    self.assertIn("SL-SNK-002", result.stderr)
                    self.assertNotIn("warning: SL-SNK-002", result.stderr)
        schema = self.estate / "sinks/schemas/segment_spec.order_completed.schema.yaml"
        for content, code in (("minProperties: -1\n", "SL-EVT-002"), ("type: [\n", "SL-READ-001")):
            with self.subTest(code=code):
                schema.write_text(content)
                self.assertEqual(self.check().returncode, 1)
                result = self.make("check")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(code, result.stderr)
                self.assertNotIn(f"warning: {code}", result.stderr)

    def test_a_sink_profile_is_read_once_and_a_failed_read_fails(self):
        self.example()
        sinks = self.estate / "sinks"
        (sinks / "a_crm.yaml").write_text((sinks / "crm.yaml").read_text().replace("sink: crm", "sink: a_crm")
                                          .replace("enabled: true", "enabled: false"))
        (sinks / "schemas/crm.order.schema.yaml").write_text("$ref: '#/$defs/missing'\n")
        reads = []

        def read(path):
            if Path(path) == Path("sinks/crm.yaml"):
                reads.append(path)
                if len(reads) == 1:
                    raise OSError("EXAMPLE_ONLY")
            return path.read_text()

        # The enabled sink cannot be read: that fails the check, also where a sink that is off shares its schema.
        with contextlib.chdir(self.estate):
            found = check(checker.Estate(Path.cwd()), None, read=read)[0]
        self.assertIn(("SL-READ-004", "sinks/crm.yaml"), [(d.code, d.file) for d in found if d.severity == "error"])
        self.assertEqual(len(reads), 1)
        self.assertNotIn("EXAMPLE_ONLY", str(found))

    def test_a_sink_that_is_off_gets_every_check_as_warnings(self):
        self.example()
        source = (self.estate / "events/commerce/order.placed.v1.schema.yaml").read_text()
        (self.estate / "events/commerce/order.paid.v1.schema.yaml").write_text(
            source.replace("order.placed", "order.paid").replace("/order.placed/", "/order.paid/"))
        posthog = self.estate / "sinks/posthog.yaml"
        posthog.write_text(posthog.read_text().replace("enabled: true", "enabled: false")
                           .replace("name_transform: identity", "name_transform: explicit"))
        mapping = ("  - {{event: event:commerce/order.{}, major: 1, name: orders, fixtures: [sinks/fixtures/ga4/none],\n"
                   "     payload_schema: sinks/schemas/segment_spec.order_completed.schema.yaml}}\n")
        ga4 = self.estate / "sinks/ga4.yaml"
        ga4.write_text("sink: ga4\nenabled: false\nname_transform: identity\nconstraints: {max_name: 5}\n"
                       "events: [event:commerce/nothing.happened]\nmappings:\n" + mapping.format("placed") + mapping.format("paid"))
        findings = [
            ("SL-SNK-005", "sinks/ga4.yaml", "mappings[0] lacks a fixture pair at sinks/fixtures/ga4/none"),
            ("SL-SNK-005", "sinks/ga4.yaml", "mappings[1] lacks a fixture pair at sinks/fixtures/ga4/none"),
            ("SL-SNK-010", "sinks/ga4.yaml",
             "the name event:commerce/order.paid maps to has 6 characters, over max_name 5"),
            ("SL-SNK-010", "sinks/ga4.yaml",
             "the name event:commerce/order.placed maps to has 6 characters, over max_name 5"),
            ("SL-SNK-011", "sinks/ga4.yaml",
             "sink name collision: event:commerce/order.paid and event:commerce/order.placed map to the same name"),
            ("SL-SNK-009", "sinks/posthog.yaml", "explicit name required for event:commerce/order.paid"),
            ("SL-SNK-009", "sinks/posthog.yaml", "explicit name required for event:commerce/order.placed"),
            ("SL-REF-004", "sinks/ga4.yaml", "dangling reference event:commerce/nothing.happened")]
        # Off, each finding is a warning with its own code and says why; check passes.
        result = self.check("--json")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual([(d["code"], d["file"], d["message"]) for d in json.loads(result.stdout) if d["severity"] == "warning"],
                         [(code, file, f"{message} (a warning while the sink is off, enabled: false)")
                          for code, file, message in findings])
        # Switched on, the same findings fail.
        for sink in (posthog, ga4):
            sink.write_text(sink.read_text().replace("enabled: false", "enabled: true"))
        result = self.check("--json")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([(d["code"], d["file"], d["message"]) for d in json.loads(result.stdout) if d["severity"] != "note"],
                         findings)

    def test_names_must_be_strings_and_dates_stay_strings(self):
        self.example()
        (self.estate / "sinks/bigquery.yaml").unlink()  # it lands in the columns renamed here
        contract, sink = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/crm.yaml"
        fixture = self.estate / "sinks/fixtures/crm/order.basic/input.json"
        originals = {file: file.read_text() for file in (contract, sink, fixture)}
        contract_text, sink_text = originals[contract], originals[sink]
        # Plain dates stay strings, as datacontract-cli reads them.
        contract.write_text(contract_text.replace("{name: currency,", "{name: currency, physicalName: 2026-01-01,"))
        sink.write_text(sink_text.replace("[currency, columns.currency]", "[2026-01-01, columns.2026-12-01]"))
        fixture.write_text(fixture.read_text().replace('"currency"', '"2026-01-01"'))
        found, exported = self.checked()
        self.assertEqual(found, [])
        self.assertIn(["2026-01-01", "columns.2026-12-01"], exported["sinks"][0]["fields"])
        self.assertEqual(json.loads(dumps(exported))["definitions"]["dataset:commerce/orders"]["columns"]["2026-01-01"]["name"],
                         "currency")
        # A name YAML reads as a boolean or a number must be quoted.
        cases = [
            ({contract: contract_text.replace("{name: currency,", "{name: currency, physicalName: true,")},
             "contracts/commerce/orders.odcs.yaml:schema[0].properties[2].physicalName: must be a string; quote it (YAML reads True)"),
            ({contract: contract_text.replace("{name: currency,", "{name: 010,")},
             "contracts/commerce/orders.odcs.yaml:schema[0].properties[2].name: must be a string; quote it (YAML reads 10)"),
            ({contract: contract_text.replace("dataset: commerce}", "dataset: 15}")},
             "contracts/commerce/orders.odcs.yaml:servers[0].dataset: must be a string; quote it (YAML reads 15)"),
            ({sink: sink_text.replace("name: order\n", "name: false\n")},
             "sinks/crm.yaml:mappings[0].name: must be a string; quote it (YAML reads False)"),
            ({sink: sink_text.replace("dataset: dataset:commerce/orders", "dataset: 0.5")},
             "sinks/crm.yaml:mappings[0].dataset: must be a string; quote it (YAML reads 0.5)"),
            ({sink: sink_text.replace("[currency, columns.currency]", "[currency, true]")},
             "sinks/crm.yaml:mappings[0].fields[2][1]: must be a string; quote it (YAML reads True)"),
        ]
        for edits, error in cases:
            with self.subTest(error):
                for file, text in originals.items():
                    file.write_text(edits.get(file, text))
                self.assertEqual(self.checked()[0], [f"SL-READ-005 {error}"])

    def test_schema_checked_yaml_uses_core_scalar_types(self):
        self.example()
        contract, segment = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/segment_spec.yaml"
        contract_text = contract.read_text()
        for value in ("019", "010", "0o10", "0x10", "1.5e1"):
            with self.subTest(value):
                contract.write_text(contract_text.replace("{name: currency,", f"{{name: currency, physicalName: {value},"))
                self.assertIn("must be a string; quote it", "\n".join(self.checked()[0]))
        contract.write_text(contract_text)
        segment.write_text(segment.read_text().replace("{unique_after_mapping: true}", "{unique_after_mapping: true, max_name: 1_5}"))
        self.assertEqual(self.checked()[0], ['SL-SNK-022 sinks/segment_spec.yaml: /constraints/max_name: fails type: "integer"'])
        original = (EXAMPLE / segment.relative_to(self.estate)).read_text()
        for field, tag, value in (("enabled", "bool", "off"), ("max_name", "int", "1_000"),
                                  ("max_name", "float", "1_000")):
            with self.subTest(tag):
                end = f"enabled: !!{tag} {value}" if field == "enabled" else "\n".join(
                    ("enabled: true", f"constraints: {{max_name: !!{tag} {value}}}"))
                segment.write_text(original.replace("enabled: true", end).replace(
                    "constraints: {unique_after_mapping: true}\n", ""))
                error = self.checked()[0]
                self.assertEqual(len(error), 1)
                self.assertIn(f"cannot read the value as !!{tag}", error[0])

    def test_the_export_is_strict_json(self):
        self.example()
        contract, sink = self.estate / "contracts/commerce/orders.odcs.yaml", self.estate / "sinks/crm.yaml"
        service = self.estate / "services/commerce.checkout/catalog-info.yaml"
        contract_text, service_text, sink_text = contract.read_text(), service.read_text(), sink.read_text()
        column = "SL-CON-006 contracts/commerce/orders.odcs.yaml: /schema/0/properties/1/physicalType: fails type: \"string\""
        unevaluated = ("SL-CON-006 contracts/commerce/orders.odcs.yaml: /schema/0/properties/1: "
                       "Unevaluated properties are not allowed ('customProperties', 'name' were unexpected)")
        component, api = service_text.split("---\n")
        before = "{name: customer_id, logicalType: string, physicalType: STRING,"
        cases = [
            ({contract: contract_text.replace(before, before.replace("STRING", "{1: STRING, mode: NULLABLE}"))},
             [unevaluated, column]),
            ({contract: contract_text.replace(before, before.replace("STRING,", ".nan,"))}, [unevaluated, column]),
            ({contract: contract_text.replace(before, before.replace("STRING,", "[-.inf],"))}, [unevaluated, column]),
            ({service: service_text.replace("lifecycle: production", "lifecycle: 2026-01-01", 1)},
             ["SL-READ-005 services/commerce.checkout/catalog-info.yaml:doc[1].spec: "
              "lifecycle has no strict JSON form: datetime.date(2026, 1, 1) is not JSON"]),
            # An API is not exported, so the export does not read its lifecycle.
            ({service: component + "---\n" + api.replace("lifecycle: production", "lifecycle: 2026-01-01")}, []),
        ]
        for edits, errors in cases:
            with self.subTest(errors):
                for file, text in ((contract, contract_text), (service, service_text)):
                    file.write_text(edits.get(file, text))
                self.assertEqual(self.checked()[0], errors)
        contract.write_text(contract_text)
        service.write_text(service_text)
        # Only true and false spellings have boolean type in YAML 1.2 core.
        for value in ("false", "off", "yes", "no", "on", '"off"'):
            with self.subTest(value):
                sink.write_text(sink_text.replace("enabled: true", f"enabled: {value}"))
                found, exported = self.checked()
                errors = [] if value == "false" else ['SL-SNK-022 sinks/crm.yaml: /enabled: fails type: "boolean"']
                self.assertEqual((found, exported["sinks"]), (errors, []))

    def test_the_statuses_the_export_carries_are_checked(self):
        self.example()
        event, contract = self.estate / "events/commerce/order.placed.v1.schema.yaml", self.estate / "contracts/commerce/orders.odcs.yaml"
        service = self.estate / "services/commerce.checkout/catalog-info.yaml"
        originals = {file: file.read_text() for file in (event, contract, service)}
        major = "SL-EVT-013 events/commerce/order.placed.v1.schema.yaml:x-event.status: must be draft, active or retired"
        cases = [
            ({event: originals[event].replace("  status: active\n", "  status: deprecated\n")}, [major]),
            ({event: originals[event].replace("  status: active\n", "")}, [major]),
            ({contract: originals[contract].replace("status: active", "status: [retired]")},
             ['SL-CON-006 contracts/commerce/orders.odcs.yaml: /status: fails type: "string"']),
            ({service: originals[service].replace("lifecycle: production", "lifecycle: [production]", 1)},
             ["SL-READ-005 services/commerce.checkout/catalog-info.yaml:doc[1].spec.lifecycle: must be a string"]),
            ({contract: originals[contract].replace("\nstatus: active\n", "\nstatus: null\n")},
             ['SL-CON-006 contracts/commerce/orders.odcs.yaml: /status: fails type: "string"']),
            ({service: originals[service].replace("lifecycle: production", "lifecycle: null", 1)},
             ["SL-READ-005 services/commerce.checkout/catalog-info.yaml:doc[1].spec.lifecycle: must be a string"]),
            ({contract: originals[contract].replace("\nstatus: active\n", "\n")}, []),
            # Any string passes: ODCS status is free text, and a linked repository compares it as written.
            ({contract: originals[contract].replace("status: active", "status: deprecated")}, []),
        ]
        for edits, errors in cases:
            with self.subTest(errors):
                for file, text in originals.items():
                    file.write_text(edits.get(file, text))
                self.assertEqual(self.checked()[0], errors)

    def test_a_malformed_mapping_never_hides_other_errors(self):
        self.example()
        sink = self.estate / "sinks/crm.yaml"
        text = sink.read_text()
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("producer: component:commerce/checkout", "producer: component:commerce/gone"))
        dangling = ("SL-REF-004 events/commerce/order.placed.v1.schema.yaml:x-event.producer: "
                    "dangling reference component:commerce/gone")
        second = ("  - dataset: dataset:commerce/orders\n    name: {name}\n    fields: {fields}\n"
                  "    payload_schema: sinks/schemas/crm.order.schema.yaml\n    fixtures: [sinks/fixtures/crm/order.basic]\n")
        fields = "[[order_id, columns.id]]"
        cases = [
            (second.format(name="", fields=fields), "SL-READ-005 sinks/crm.yaml:mappings[1].name: must be a non-empty string"),
            (second.format(name="7", fields=fields), "SL-READ-005 sinks/crm.yaml:mappings[1].name: must be a string; quote it (YAML reads 7)"),
            (second.format(name="other", fields=fields).replace("dataset:commerce/orders", "null", 1),
             "SL-READ-005 sinks/crm.yaml:mappings[1].dataset: must be a non-empty string"),
            (second.format(name="other", fields="[]"), "SL-READ-005 sinks/crm.yaml:mappings[1].fields: "
             "must be a non-empty list of [column, target] pairs"),
            (second.format(name="other", fields="[[ab]]"), "SL-READ-005 sinks/crm.yaml:mappings[1].fields[0]: "
             "must be a [column, target] pair"),
            (second.format(name="other", fields="[[order_id, columns.id], [order_id, 1]]"),
             "SL-READ-005 sinks/crm.yaml:mappings[1].fields[1][1]: must be a string; quote it (YAML reads 1)"),
            (second.format(name="other", fields=f"[[order_id, columns.id], [order_id, columns.id]]"),
             "SL-READ-005 sinks/crm.yaml:mappings[1].fields[1]: repeats mappings[1].fields[0]"),
        ]
        for extra, error in cases:
            with self.subTest(error):
                sink.write_text(text + extra)
                found, exported = self.checked()
                self.assertEqual(found, [error, dangling])
                self.assertEqual([row["name"] for row in exported["sinks"]], ["order"] + (["other"] if "repeats" in error else []))
                dumps(exported)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("SL-CLI-002", result.stderr)
                self.assertIn(dangling, result.stderr)

    def test_codeowners_allow_any_reviewer_for_a_catalog_of_groups(self):
        # An org catalog of groups needs coverage and has no spec.owner to compare.
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace('org: ""', "org: acme"))
        (self.estate / "org/catalog-info.yaml").write_text(
            "apiVersion: backstage.io/v1alpha1\nkind: Group\nmetadata: {namespace: default, name: core}\n"
            "spec: {type: team, children: []}\n")
        (self.estate / "CODEOWNERS").write_text("* @acme/core\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codeowners_take_user_owners(self):
        # A user owns a service: CODEOWNERS names the login, and owner fields elsewhere accept the user too.
        self.example()
        user = ("---\napiVersion: backstage.io/v1alpha1\nkind: User\nmetadata: {namespace: default, name: jane-doe}\n"
                "spec: {memberOf: [group:default/commerce]}\n")
        with (self.estate / "org/catalog-info.yaml").open("a") as catalog:
            catalog.write(user)
        service = self.estate / "services/commerce.checkout/catalog-info.yaml"
        service.write_text(service.read_text().replace("owner: group:default/commerce", "owner: user:default/jane-doe"))
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("owner: group:default/commerce", "owner: user:default/jane-doe"))
        codeowners = self.estate / "CODEOWNERS"
        original = codeowners.read_text()
        codeowners.write_text(original.replace("/services/commerce.checkout/ @acme/commerce", "/services/commerce.checkout/ @jane-doe"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        codeowners.write_text(original)
        result = self.check()
        self.assertEqual(self.errors(result), ["services/commerce.checkout/catalog-info.yaml: CODEOWNERS expected @jane-doe"])
        codeowners.write_text(original.replace("/services/commerce.checkout/ @acme/commerce", "/services/commerce.checkout/ @jane-doe"))
        catalog = self.estate / "org/catalog-info.yaml"
        catalog.write_text(catalog.read_text().replace("{namespace: default, name: jane-doe}", "{namespace: commerce, name: jane-doe}"))
        result = self.check()
        self.assertIn("org/catalog-info.yaml: users must use the default namespace", self.errors(result))
        self.assertIn("events/commerce/order.placed.v1.schema.yaml:x-event.owner: dangling reference user:default/jane-doe",
                      self.errors(result))

    def test_diagnostics_are_machine_readable_on_every_exit(self):
        self.example()
        result = self.check("--json")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([(d["code"], d["severity"]) for d in json.loads(result.stdout)],
                         [("SL-GIT-001", "note"), ("SL-SNK-008", "note"), ("SL-SNK-008", "note"), ("SL-SNK-008", "note")])
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("producer: component:commerce/checkout", "producer: component:commerce/gone"))
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        fixture.write_text(fixture.read_text().replace('"placed_at": "2026-12-16T08:30:00Z"', '"placed_at": "never"'))
        errors = [
            {"file": "events/fixtures/commerce/order.placed.v1/basic.json", "path": "$.placed_at", "code": "SL-EVT-009",
             "severity": "error", "message": 'fails format: "date-time"'},
            {"file": "events/commerce/order.placed.v1.schema.yaml", "path": "x-event.producer", "code": "SL-REF-004",
             "severity": "error", "message": "dangling reference component:commerce/gone"},
        ]
        result = self.check("--json")
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertEqual([d for d in json.loads(result.stdout) if d["severity"] == "error"], errors)
        # Human output keeps each message and puts the code first.
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual([line for line in result.stderr.splitlines() if line.startswith("SL-")], [
            "SL-EVT-009 events/fixtures/commerce/order.placed.v1/basic.json: $.placed_at: fails format: \"date-time\"",
            "SL-REF-004 events/commerce/order.placed.v1.schema.yaml:x-event.producer: dangling reference component:commerce/gone"])
        # index prints its JSON with the errors in it; --cedar prints nothing it could feed to Cedar.
        result = cli("index", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        index = json.loads(result.stdout)
        self.assertIn("event:commerce/order.placed", index["definitions"])
        self.assertEqual([d for d in index["diagnostics"] if d["severity"] == "error"], errors)
        result = cli("index", "--cedar", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        # Failures before the check are diagnostics too.
        for args, status, code in ((["check", "--json", "--bogus"], 2, "SL-CLI-001"),
                                   (["check", "--json", "--root", str(self.tmp / "missing")], 1, "SL-CLI-001"),
                                   (["check", "--json", "--root", str(self.estate), "--base", "main"], 1, "SL-GIT-003")):
            with self.subTest(args):
                result = cli(*args, cwd=self.tmp)
                self.assertEqual((result.returncode, result.stderr), (status, ""))
                self.assertEqual([(d["code"], d["severity"]) for d in json.loads(result.stdout)], [(code, "error")])
        result = cli("index", "--root", str(self.tmp / "missing"), cwd=self.tmp)
        self.assertEqual((result.returncode, json.loads(result.stdout)["definitions"]), (1, {}))
        result = cli("check", "--root", str(self.tmp / "missing"), cwd=self.tmp)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertTrue(result.stderr.startswith("SL-CLI-001 stringline: --root "), result.stderr)

    def test_a_duplicate_definition_names_every_file(self):
        self.example()
        (self.estate / "policies/extra.cedar").write_text('@id("commerce.orders_agent_read")\npermit (principal, action, resource);\n')
        message = "duplicate definition of policy:commerce/orders_agent_read, also in policies/extra.cedar"
        result = self.check("--json")
        self.assertEqual([d for d in json.loads(result.stdout) if d["severity"] == "error"], [
            {"file": "policies/commerce.cedar", "path": None, "code": "SL-REF-005", "severity": "error", "message": message}])
        self.assertEqual(self.errors(self.check()), [f"policies/commerce.cedar: {message}"])

    def test_schemas_keep_to_the_reference_subset(self):
        self.example()
        os.chdir(self.estate)

        def errors():
            found, *_ = check(checker.Estate(Path.cwd()), None)
            return [(d.code, d.file, d.path, d.message) for d in found if d.severity == "error"]

        event, sink = "events/commerce/order.placed.v1.schema.yaml", "sinks/schemas/segment_spec.order_completed.schema.yaml"
        originals = {name: Path(name).read_text() for name in (event, "events/_shared.schema.yaml", sink)}
        # Each other way to name or find a schema is refused where it stands, in an event, a shared and a sink schema,
        # even in a definition nothing uses.
        forms = [
            ({"$id": "https://example.invalid/unused"}, "$id", "$id below the root"),
            ({"$schema": "https://json-schema.org/draft/2020-12/schema"}, "$schema", "$schema below the root"),
            *(({keyword: value}, keyword, keyword) for keyword, value in (
                ("$dynamicRef", "#unused"), ("$dynamicAnchor", "unused"), ("$anchor", "unused"), ("$recursiveRef", "#"),
                ("definitions", {"id": {"type": "string"}}))),
            # Only plain characters: no percent-encoding, pointer escapes, query, backslash or absolute path.
            *(({"$ref": ref}, "$ref", f"$ref {ref}") for ref in (
                "https://example.invalid/money.json", "//example.invalid/money.json", f"{Path.cwd()}/events/_shared.schema.yaml",
                f"%2F{str(Path.cwd()).lstrip('/')}/events/_shared.schema.yaml", "?v=1#/$defs/unused", "?#/$defs/unused",
                "#", "#unused", "#/$defs", "#/$defs/unused/type", "#/$defs/a~1b", "#/$defs/a~2b", "#/$defs/a%20b",
                "#/properties", "#/anyOf/0", "../_shared.schema.yaml#", "..\\_shared.schema.yaml", "https://[bad")),
        ]
        for name, text in originals.items():
            for form, keyword, label in forms:
                with self.subTest(name, form=form):
                    schema = yaml.safe_load(text)
                    schema["$defs"] = {**schema.get("$defs", {}), "unused": form}
                    Path(name).write_text(json.dumps(schema))
                    self.assertEqual(errors(), [("SL-EVT-012", name, f"/$defs/unused/{keyword}", f"{label} {UNSUPPORTED}")])
            Path(name).write_text(text)
        # Earlier bypasses: an array index with a sign or a leading zero, directly, through a definition named like a
        # keyword or by the schema's own $id; a nested resource reached by $dynamicRef; a YAML alias in two resources;
        # and a keyword in a subschema that only annotates.
        branches = {"anyOf": [{"type": "number"}, {"type": "object"}]}
        absolute = "https://example.invalid/s"
        cases = [
            (sink, {"$ref": "#/anyOf/-1", **branches}, "/$ref", "$ref #/anyOf/-1"),
            (sink, {"$ref": "#/anyOf/01", **branches}, "/$ref", "$ref #/anyOf/01"),
            (sink, {"$ref": "#/$defs/default", "$defs": {"default": {"$ref": "#/anyOf/-1"}}, **branches},
             "/$defs/default/$ref", "$ref #/anyOf/-1"),
            (sink, {"$id": absolute, "$ref": f"{absolute}#/anyOf/-1", **branches}, "/$ref", f"$ref {absolute}#/anyOf/-1"),
            (sink, "$id: https://example.invalid/root\nx: {'01': {type: object}}\n$defs:\n  check: &check {$ref: '#/x/01'}\n"
                   "allOf:\n  - $id: child\n    x: [{type: number}, {type: object}]\n    allOf: [*check]\n",
             "/$defs/check/$ref", "$ref #/x/01"),
            (sink, {"contentMediaType": "application/json", "contentSchema": {"$anchor": "a"}}, "/contentSchema/$anchor",
             "$anchor"),
            # A pointer names the source as written, before the reference beside it is inlined.
            (sink, {"$defs": {"x": {}}, "$ref": "#/$defs/x", "allOf": [{"$ref": "#/bad"}]}, "/allOf/0/$ref", "$ref #/bad"),
            # A schema value of dependencies is a subschema; a list of names is data.
            (sink, {"dependencies": {"order_id": {"$ref": "#/bad"}, "currency": ["order_id"]}}, "/dependencies/order_id/$ref",
             "$ref #/bad"),
        ]
        nested = {"$id": "https://example.invalid/order", "$defs": {"id": {"type": "number"}},
                  "properties": {"order_id": {"$ref": "#/$defs/id"}}}
        schema = yaml.safe_load(originals[event])
        cases += [
            (event, schema | {"$defs": {"id": {"type": "string"}}, "definitions": {"order": nested},
                              "$dynamicRef": "https://example.invalid/order"}, "/$dynamicRef", "$dynamicRef"),
            (event, schema | {"definitions": {"order": nested | {"$defs": {"id": {"type": "string"}}}}},
             "/definitions", "definitions"),
            (event, schema | {"$defs": {"order": nested}, "allOf": [{"$ref": "#/$defs/order"}]}, "/$defs/order/$id",
             "$id below the root"),
            (event, schema | {"dependencies": {"order_id": {"$ref": "#/anyOf/1"}}}, "/dependencies/order_id/$ref",
             "$ref #/anyOf/1"),
        ]
        schema = yaml.safe_load(originals["events/_shared.schema.yaml"])
        cases.append(("events/_shared.schema.yaml",
                      schema | {"$defs": schema["$defs"] | {"unused": {"dependencies": {"a": {"$ref": "#/anyOf/1"}}}}},
                      "/$defs/unused/dependencies/a/$ref", "$ref #/anyOf/1"))
        for name, schema, at, label in cases:
            with self.subTest(name, schema=schema):
                Path(name).write_text(schema if isinstance(schema, str) else json.dumps(schema))
                self.assertEqual(errors(), [("SL-EVT-012", name, at, f"{label} {UNSUPPORTED}")])
                Path(name).write_text(originals[name])
        # The two supported forms, from an event and from a sink: #/$defs/<name> in the same file and a shared schema by
        # relative path. A $id at the root, a property named $id and names in dependencies are allowed.
        schema = yaml.safe_load(originals[event])
        schema["$defs"] = {"customer": {"type": "string", "minLength": 1}}
        schema["properties"]["customer_id"] = {"$ref": "#/$defs/customer"}
        Path(event).write_text(json.dumps(schema))
        Path(sink).write_text(json.dumps({
            "$id": absolute, "$ref": "#/$defs/01", "$defs": {"01": {"type": "object"}}, "dependencies": {"order_id": ["currency"]},
            "properties": {"$id": {"type": "string"}, "order_id": {"$ref": "../../events/_shared.schema.yaml#/$defs/order_id"}}}))
        self.assertEqual(errors(), [])
        # The referenced definitions apply.
        Path(sink).write_text(json.dumps({"properties": {"order_id": {"$ref": "#/$defs/n"}}, "$defs": {"n": {"type": "number"}}}))
        self.assertEqual([(code, message) for code, _, _, message in errors()],
                         [("SL-SNK-006", 'fails type: "number"')])
        # A merge base outside the subset is noted and not compared, so one change can bring it inside.
        Path(sink).write_text(originals[sink])
        Path(event).write_text(json.dumps(yaml.safe_load(originals[event]) | {"definitions": {}}))
        commit(self.estate)
        Path(event).write_text(originals[event])
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"note: SL-EVT-012 {event} (merge-base): /definitions: definitions {UNSUPPORTED}; "
                      "compatibility is not checked", result.stderr.splitlines())

    def test_a_shared_schema_is_checked_from_its_own_root(self):
        self.example()
        shared = self.estate / "events/_shared.schema.yaml"
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        originals = {file: file.read_text() for file in (shared, event, fixture)}
        whole = originals[event].replace("type: object\nrequired",
                                         "allOf: [{$ref: '../_shared.schema.yaml', type: object}]\ntype: object\nrequired")
        # A shared schema's root $id and $schema stay at its root when it is inlined whole: no nested $id, and its
        # patterns are still ECMAScript.
        shared.write_text(originals[shared] + "$id: https://example.invalid/shared\n")
        (self.estate / "events/_shared").mkdir()
        (self.estate / "events/_shared/text.schema.yaml").write_text(
            "$schema: https://json-schema.org/draft/2020-12/schema\n$id: https://example.invalid/text\n"
            "type: string\npattern: '^\\p{Ll}'\n")
        event.write_text(whole.replace("customer_id: {type: string,", "customer_id: {$ref: ../_shared/text.schema.yaml,"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        fixture.write_text(originals[fixture].replace('"customer-7"', '"Customer-7"'))
        self.assertEqual(self.errors(self.check()), [
            "events/fixtures/commerce/order.placed.v1/basic.json: $.customer_id: fails pattern: \"^\\\\p{Ll}\""])
        # Compared with a merge base whose shared schema has a root $id, a tightened bound still breaks.
        fixture.write_text(originals[fixture])
        event.write_text(whole)
        commit(self.estate)
        shared.write_text(originals[shared])
        event.write_text(whole.replace("customer_id: {type: string, minLength: 1,", "customer_id: {type: string, minLength: 2,"))
        result = self.check()
        self.assertIn("SL-EVO-001 events/commerce/order.placed.v1.schema.yaml: /properties/customer_id: tightened minLength "
                      "(1 -> 2)", result.stderr.splitlines())
        self.assertNotIn("compatibility is not checked", result.stderr)

    def test_a_reference_that_cannot_be_read_never_aborts_the_run(self):
        self.example()
        output = self.estate / "sinks/schemas/segment_spec.order_completed.schema.yaml"
        name = "sinks/schemas/segment_spec.order_completed.schema.yaml"
        (output.parent / "loop").symlink_to("loop")
        (self.estate / "events/_shared").mkdir()
        (self.estate / "events/_shared/loop.schema.yaml").symlink_to("loop.schema.yaml")
        # A path that is no shared schema is refused unread; a shared one that cannot be read is reported at the $ref.
        cases = (
            ("loop", "SL-EVT-012", f"$ref loop {UNSUPPORTED}"),
            ("../../events/_shared/loop.schema.yaml", "SL-EVT-011", "$ref ../../events/_shared/loop.schema.yaml: cannot read "
             "(Too many levels of symbolic links) at events/_shared/loop.schema.yaml"),
        )
        for ref, code, message in cases:
            with self.subTest(ref):
                output.write_text(json.dumps({"$ref": ref}))
                expected = {"file": name, "path": "/$ref", "code": code, "severity": "error", "message": message}
                result = self.check("--json")
                self.assertEqual((result.returncode, result.stderr), (1, ""))
                self.assertIn(expected, json.loads(result.stdout))
                result = cli("index", "--root", str(self.estate), cwd=self.tmp)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(expected, json.loads(result.stdout)["diagnostics"])

    def test_a_schema_that_is_not_utf8_is_unreadable_where_it_is_referenced(self):
        self.example()
        with (self.estate / "events/_shared.schema.yaml").open("ab") as file:
            file.write(b"# caf\xe9\n")
        errors = [line for line in self.check().stderr.splitlines() if not line.startswith(("note: ", "warning: "))]
        self.assertEqual(errors, [
            "SL-READ-004 events/_shared.schema.yaml: not UTF-8 text",
            "SL-EVT-011 events/commerce/order.placed.v1.schema.yaml: /properties/order_id/$ref: "
            "$ref ../_shared.schema.yaml#/$defs/order_id: not UTF-8 text at events/_shared.schema.yaml"])

    def test_a_shared_reference_stays_shared_through_links(self):
        self.example()
        output = self.estate / "sinks/schemas/segment_spec.order_completed.schema.yaml"
        name = "sinks/schemas/segment_spec.order_completed.schema.yaml"
        shared_dir = self.estate / "events/_shared"
        shared_dir.mkdir()
        (self.tmp / "other.schema.yaml").write_text("type: object\n")
        (shared_dir / "alias.schema.yaml").symlink_to("../../../other.schema.yaml")
        (shared_dir / "event.schema.yaml").symlink_to("../commerce/order.placed.v1.schema.yaml")
        (shared_dir / "object.schema.yaml").write_text("type: object\n")
        (shared_dir / "same.schema.yaml").symlink_to("object.schema.yaml")

        def refused(ref, landing):
            output.write_text(json.dumps({"$ref": ref}))
            result = self.check("--json")
            self.assertEqual((result.returncode, result.stderr), (1, ""))
            self.assertIn({"file": name, "path": "/$ref", "code": "SL-EVT-012", "severity": "error",
                           "message": f"$ref {ref} through a link to {landing} {UNSUPPORTED}"}, json.loads(result.stdout))

        # The path is checked as written and again where its links lead on disk.
        refused("../../events/_shared/alias.schema.yaml", "a file outside the estate")
        refused("../../events/_shared/event.schema.yaml", "events/commerce/order.placed.v1.schema.yaml")
        output.write_text(json.dumps({"$ref": "../../events/_shared/same.schema.yaml"}))
        for name_ in ("alias", "event"):
            (shared_dir / f"{name_}.schema.yaml").unlink()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # A linked directory is followed the same way.
        shutil.rmtree(shared_dir)
        (self.tmp / "outside").mkdir()
        (self.tmp / "outside/x.schema.yaml").write_text("type: object\n")
        shared_dir.symlink_to("../../outside")
        refused("../../events/_shared/x.schema.yaml", "a file outside the estate")

    def test_a_shared_schema_that_links_elsewhere_is_not_read(self):
        self.example()
        shared_dir = self.estate / "events/_shared"
        shared_dir.mkdir()
        (self.tmp / "other.schema.yaml").write_text("$dynamicRef: '#x'\n")  # reported if it were read
        (shared_dir / "alias.schema.yaml").symlink_to("../../../other.schema.yaml")
        (shared_dir / "event.schema.yaml").symlink_to("../commerce/order.placed.v1.schema.yaml")
        (shared_dir / "object.schema.yaml").write_text("type: object\n")
        (shared_dir / "same.schema.yaml").symlink_to("object.schema.yaml")
        unsupported = "is not supported in Stringline estates; a shared schema is a file in events/_shared/"
        self.assertEqual(self.errors(self.check()), [
            f"events/_shared/alias.schema.yaml: a link to a file outside the estate {unsupported}",
            f"events/_shared/event.schema.yaml: a link to events/commerce/order.placed.v1.schema.yaml {unsupported}"])

    def test_a_link_loop_behind_a_shared_name_cannot_be_read(self):
        self.example()
        shared_dir = self.estate / "events/_shared"
        shared_dir.mkdir()
        (shared_dir / "alias.schema.yaml").symlink_to("loop")
        (shared_dir / "loop").symlink_to("loop")
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("tax_minor: {$ref: ../_shared.schema.yaml#/$defs/money_minor}",
                                                   "tax_minor: {$ref: ../_shared/alias.schema.yaml}"))
        lines = self.check().stderr.splitlines()
        loop = os.strerror(errno.ELOOP)
        self.assertIn(f"SL-READ-004 events/_shared/alias.schema.yaml: {loop}", lines)
        self.assertIn("SL-EVT-011 events/commerce/order.placed.v1.schema.yaml: /properties/tax_minor/$ref: "
                      f"$ref ../_shared/alias.schema.yaml: cannot read ({loop}) at events/_shared/alias.schema.yaml", lines)
        self.assertEqual([line for line in lines if "SL-EVT-012" in line], [])

    def test_a_bad_payload_reference_never_aborts_the_run(self):
        self.example()
        output = self.estate / "sinks/schemas/segment_spec.order_completed.schema.yaml"
        output.write_text("$ref: '#/$defs/not_here'\n")
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        original = event.read_text()
        event.write_text(original.replace("type: object\nrequired", "$dynamicRef: '#unknown'\ntype: object\nrequired"))
        (self.estate / "sinks/zzz.yaml").write_text("sink: zzz\n")
        # Each reference is reported once against its schema, and the sink after them is still checked.
        errors = [
            {"file": "events/commerce/order.placed.v1.schema.yaml", "path": "/$dynamicRef", "code": "SL-EVT-012",
             "severity": "error", "message": f"$dynamicRef {UNSUPPORTED}"},
            {"file": "sinks/schemas/segment_spec.order_completed.schema.yaml", "path": "/$ref", "code": "SL-EVT-011",
             "severity": "error", "message": "$ref #/$defs/not_here: sinks/schemas/segment_spec.order_completed.schema.yaml "
                                             "has nothing at /$defs/not_here"},
            {"file": "sinks/zzz.yaml", "path": "", "code": "SL-SNK-022", "severity": "error",
             "message": "'enabled' is a required property"},
            {"file": "sinks/zzz.yaml", "path": "", "code": "SL-SNK-022", "severity": "error",
             "message": "'name_transform' is a required property"},
        ]
        result = self.check("--json")
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertEqual([d for d in json.loads(result.stdout) if d["severity"] == "error"], errors)
        result = cli("index", "--root", str(self.estate), cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        index = json.loads(result.stdout)
        self.assertIn("event:commerce/order.placed", index["definitions"])
        self.assertEqual([d for d in index["diagnostics"] if d["severity"] == "error"], errors)
        # A reference to another file is never fetched.
        output.write_text("$ref: 'https://example.invalid/order.json'\n")
        self.assertIn("sinks/schemas/segment_spec.order_completed.schema.yaml: /$ref: $ref https://example.invalid/order.json "
                      f"{UNSUPPORTED}", self.errors(self.check()))
        # A payload_schema that is missing or no path names the mapping.
        shutil.copy(EXAMPLE / output.relative_to(self.estate), output)
        event.write_text(original)
        (self.estate / "sinks/zzz.yaml").unlink()
        sink = self.estate / "sinks/segment_spec.yaml"
        line = "    payload_schema: sinks/schemas/segment_spec.order_completed.schema.yaml\n"
        wrong_type = 'sinks/segment_spec.yaml: /mappings/0/payload_schema: fails type: "string"'
        for after, message in (("    payload_schema: null\n", wrong_type),
                               ("    payload_schema: 123\n", wrong_type),
                               ("", "sinks/segment_spec.yaml: /mappings/0: needs fields or payload_schema")):
            with self.subTest(after):
                sink.write_text((EXAMPLE / "sinks/segment_spec.yaml").read_text().replace(line, after))
                self.assertEqual(self.errors(self.check()), [message])

    def test_external_stays_empty(self):
        # Neither the manifest nor the check promises federation in a release.
        self.assertIn("# Keep external: {}; an estate cannot reference another estate.\n", (self.estate / "stringline.yaml").read_text())
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace("external: {}", "external: {shop: repo@v1}"))
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.errors(result), ["stringline.yaml: keep external: {}; an estate cannot reference another estate"])

    def test_init_help_says_it_adds_missing_files(self):
        result = cli("--help", cwd=self.tmp)
        self.assertIn("initialize an estate or add missing files to an existing repository", " ".join(result.stdout.split()))

    def test_a_tree_without_history_skips_only_a_head_base(self):
        for repository in (False, True):
            if repository:
                git(self.estate, "init", "-q")  # an unborn branch
            result = self.check()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("note: SL-GIT-001 no Git history", result.stderr)
            result = self.check("--base", "main")
            self.assertEqual(result.returncode, 1)
            self.assertIn("--base main needs Git history", result.stderr)

    def test_unreadable_git_fails(self):
        commit(self.estate)
        # Git's own words are never printed; they may hold a configured URL and its token.
        result = cli("check", "--json", "--root", str(self.estate), "--base", "nosuch", cwd=self.tmp)
        self.assertEqual([(d["code"], d["message"]) for d in json.loads(result.stdout)],
                         [("SL-GIT-003", "cannot find the merge base of HEAD and nosuch: unknown revision")])

        missing = str(self.tmp / "missing")
        # A missing GIT_DIR, a missing object store and a directory that is no object store.
        cases = [{"GIT_DIR": missing}, {"GIT_OBJECT_DIRECTORY": missing}, {"GIT_OBJECT_DIRECTORY": str(self.tmp)}]
        for env in cases + [None]:
            if env is None:  # a .git that Git cannot read
                shutil.rmtree(self.estate / ".git")
                (self.estate / ".git").mkdir()
            result = cli("check", "--root", str(self.estate), cwd=self.tmp, env=env)
            self.assertEqual(result.returncode, 1, env)
            self.assertIn("cannot read Git history", result.stderr)

    def test_the_core_example_step_echoes_no_base_ref(self):
        result = subprocess.run(["make", "-n", "-C", str(ROOT), "example",
                                 "BASE_REF=https://user:EXAMPLE_ONLY@example.invalid/test"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(' -C "$tmp/commerce" check', result.stdout)
        self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)

    def test_the_core_example_step_refuses_unreadable_history(self):
        root = self.tmp / "core"
        shutil.copytree(EXAMPLE, root / "examples/commerce")
        shutil.copyfile(ROOT / "Makefile", root / "Makefile")
        command = ["make", "example", "BASE_REF=HEAD", "MAKE_COMMAND=true", f"CORE_PYTHON={shlex.quote(sys.executable)}"]
        result = subprocess.run(command, cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        (root / ".git").mkdir()
        result = subprocess.run(command, cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("cannot read Git history", result.stderr)
        (root / ".git").rename(self.tmp / "unreadable-git")
        git(root, "init", "-q")
        result = subprocess.run(command, cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_core_example_step_uses_the_replaced_push_snapshot(self):
        root = self.tmp / "core"
        example = root / "examples/commerce"
        example.mkdir(parents=True)
        shutil.copyfile(ROOT / "Makefile", root / "Makefile")
        # Inspect the baseline commit the core target hands to the standalone estate.
        (example / "Makefile").write_text("check:\n\t@git show HEAD:version\n")
        version = example / "version"
        version.write_text("shared ancestor\n")
        ancestor = commit(root)
        version.write_text("replaced tip\n")
        replaced = commit(root)
        git(root, "checkout", "--detach", ancestor)
        version.write_text("new tip\n")
        commit(root)
        command = ["make", "example", f"BASE_REF={replaced}", f"CORE_PYTHON={shlex.quote(sys.executable)}"]
        for before, expected in (("", "shared ancestor"), (replaced, "replaced tip")):
            with self.subTest(before=before):
                result = subprocess.run(command, env=os.environ | {"STRINGLINE_PUSH_BEFORE": before}, cwd=root,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout.splitlines())

    def test_a_base_that_is_no_revision_is_refused_unprinted(self):
        commit(self.estate)
        # A URL in a rejected value may carry a token, an option would reach Git as one, and a path names a place.
        for value in ("https://x-access-token:secret@example.invalid/acme/estate", "git@example.invalid:acme/secret",
                      "--output=secret", "main secret", str(self.tmp / "secret")):
            for command in ("check", "index"):
                result = cli(command, "--root", str(self.estate), f"--base={value}", cwd=self.tmp)
                self.assertEqual(result.returncode, 2, (command, value))
                self.assertIn("--base takes a Git revision, such as origin/main or HEAD~1", result.stderr)
                self.assertNotIn("secret", result.stdout + result.stderr)
            # Echoed recipes name the variable, never its value.
            for target, verbose in itertools.product(("check", "index"), ("", "1")):
                result = self.make(target, f"BASE_REF={value}", f"VERBOSE={verbose}")
                self.assertNotEqual(result.returncode, 0, (target, value))
                self.assertNotIn("secret", result.stdout + result.stderr, (target, value, verbose))
        for value in ("HEAD~1", "origin/main", "main@{upstream}", "@", "v0.1.0", "HEAD^{commit}"):
            result = cli("check", "--json", "--root", str(self.estate), f"--base={value}", cwd=self.tmp)
            self.assertNotIn("--base takes", result.stdout + result.stderr, value)

    def test_an_unreadable_tracked_fixture_is_reported_with_the_rest(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")
        self.example()
        commit(self.estate)
        name = "events/fixtures/commerce/order.placed.v1/basic.json"
        (self.estate / name).chmod(0)
        self.addCleanup((self.estate / name).chmod, 0o644)
        owners = self.estate / "CODEOWNERS"
        owners.write_text(owners.read_text().replace("/org/catalog-info.yaml @acme/commerce", "/org/catalog-info.yaml @acme/other"))
        result = self.check("--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        found = {(d["code"], d["file"]) for d in json.loads(result.stdout)}
        self.assertIn(("SL-READ-004", name), found)
        self.assertIn(("SL-OWN-002", "org/catalog-info.yaml"), found)
        self.assertNotIn("SL-CLI-002", {code for code, _ in found})

    def test_a_tracked_fixture_that_is_not_utf8_is_reported_once(self):
        self.example()
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        fixture.write_bytes(b'{"order_id": "\xff"}\n')
        commit(self.estate)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.errors(result), ["events/fixtures/commerce/order.placed.v1/basic.json: not UTF-8 text"])
        self.assertIn("SL-READ-004 events/fixtures/commerce/order.placed.v1/basic.json", result.stderr)

    def test_history_steps_print_nothing_git_wrote(self):
        self.example()
        commit(self.estate)
        # Git warns about a missing alternate on every command, naming its absolute path.
        missing = str(self.tmp / "missing")
        tools = ["VACUUM=true", "DATACONTRACT=true", "JSONSCHEMA=true", "OASDIFF=true"]
        result = self.make("check", "OSSIE=true", "CEDAR=true", *tools, env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": missing})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("SL-GIT-003", result.stderr)
        self.assertNotIn(missing, result.stdout + result.stderr)

    def test_base_without_the_estate_is_reported(self):
        git(self.estate, "init", "-q")
        git(self.estate, "commit", "-q", "--allow-empty", "-m", "before the estate")
        commit(self.estate)
        result = self.check("--base", "HEAD~1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("HEAD~1 has no stringline.yaml", result.stderr)
        clean = self.check("--json")
        self.assertEqual([(d["code"], d["severity"]) for d in json.loads(clean.stdout)], [("SL-GIT-004", "note")])

    def test_an_ossie_file_named_after_no_namespace_is_reported_once(self):
        self.example()
        (self.estate / "semantic/commerce.ossie.yaml").rename(self.estate / "semantic/commerce_kpis.ossie.yaml")
        self.assertEqual(self.errors(self.check()), [
            "semantic/commerce.mapping.yaml:semantic_model_ref: missing sibling semantic/commerce.ossie.yaml",
            "semantic/commerce_kpis.ossie.yaml: commerce_kpis is not a namespace ([a-z][a-z0-9]{0,30}); "
            "name the file semantic/<namespace>.ossie.yaml and the model after its namespace"])

    def test_schema_locations_are_json_pointers(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event = self.estate / name
        event.write_text(event.read_text().replace("        sku: {type: string", "        Sku/id: {type: string")
                         .replace("customer_id: {type: string, minLength: 1", "customer_id: {type: string, minLength: -1"))
        result = self.check("--json")
        self.assertEqual([(d["code"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"], [
            ("SL-EVT-002", "/properties/customer_id/minLength"),
            ("SL-EVT-007", "/properties/items/items/properties/Sku~1id")])
        self.assertEqual(self.errors(self.check()), [
            f"{name}: /properties/customer_id/minLength: invalid schema: -1 is less than the minimum of 0",
            f"{name}: /properties/items/items/properties/Sku~1id: invalid property name Sku/id"])

    def test_property_names_any_keeps_the_keys_a_producer_sends(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event, manifest = self.estate / name, self.estate / "stringline.yaml"
        original = manifest.read_text()
        event.write_text(event.read_text().replace(
            "  placed_at: {type: string, format: date-time}\n",
            "  placed_at: {type: string, format: date-time}\n  $exception_list: {type: array}\n"
            "  google-ads: {type: object, properties: {gclid: {type: string}}}\n  a/b~c: {type: string, minLength: -1}\n"))
        # snake, the default, refuses the real keys; every pointer escapes / and ~.
        result = self.check("--json")
        self.assertEqual([(d["code"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"], [
            ("SL-EVT-002", "/properties/a~1b~0c/minLength"),
            ("SL-EVT-007", "/properties/$exception_list"),
            ("SL-EVT-007", "/properties/google-ads"),
            ("SL-EVT-007", "/properties/a~1b~0c")])
        manifest.write_text(original + "property_names: any\n")
        result = self.check("--json")
        self.assertEqual([(d["code"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"], [
            ("SL-EVT-002", "/properties/a~1b~0c/minLength")])
        event.write_text(event.read_text().replace("minLength: -1", "minLength: 1"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Names stay strings, and event IDs and file names keep their grammar.
        event.write_text(event.read_text().replace("  a/b~c:", "  1:"))
        (self.estate / "events/commerce/cart-item.added.v1.schema.yaml").write_text(event.read_text())
        self.assertEqual(self.errors(self.check()), [
            "events/commerce/cart-item.added.v1.schema.yaml: expected <entity>.<action>.v<major>.schema.yaml",
            f"{name}: /properties: property names must be strings; quote each key (YAML reads unquoted 1, true and null as "
            "other types)"])
        # The value is checked and never printed.
        for value in ("Any", "[any]", "camel"):
            with self.subTest(value):
                manifest.write_text(original + f"property_names: {value}\n")
                self.assertIn("SL-MAN-010 stringline.yaml: property_names must be snake or any", self.check().stderr)

    def test_a_key_that_is_no_string_fails_beside_a_string_key_of_the_same_text(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        event, manifest = self.estate / name, self.estate / "stringline.yaml"
        manifest.write_text(manifest.read_text() + "property_names: any\n")
        original, line = event.read_text(), "  placed_at: {type: string, format: date-time}\n"
        # In either order, and for YAML's other readings of plain text; nothing of a binary key is printed.
        for keys in (['"1"', "1"], ["1", '"1"'], ['"True"', "true"], ["true", '"True"'], ["!!binary RVhBTVBMRV9PTkxZ"]):
            with self.subTest(keys):
                event.write_text(original.replace(line, line + "".join(f"  {key}: {{type: string}}\n" for key in keys)))
                result = self.check("--json")
                self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout)
                                  if d["severity"] == "error"], [("SL-EVT-007", name, "/properties")])
                self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)

    def test_only_what_an_event_reaches_needs_snake_case_names(self):
        self.example()
        sink = self.estate / "sinks/schemas/segment_spec.order_completed.schema.yaml"
        sink.write_text(sink.read_text().split("    items:\n")[0]
                        + "    items: {$ref: ../../events/_shared.schema.yaml#/$defs/product}\n")
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + (
            "  product:\n    type: object\n    additionalProperties: false\n    required: [product-id, $name, price, quantity]\n"
            "    properties:\n      product-id: {type: string, minLength: 1}\n      $name: {type: string, minLength: 1}\n"
            "      price: {type: number, minimum: 0}\n      quantity: {type: integer, minimum: 1}\n"))
        expected = self.estate / "sinks/fixtures/segment_spec/order_completed.basic/expected.json"
        data = json.loads(expected.read_text())
        data["products"] = [{"product-id": item["sku"], "$name": item["name"], "price": item["price"],
                             "quantity": item["quantity"]} for item in data["products"]]
        expected.write_text(json.dumps(data))
        # Wire names in a shared definition that only a sink payload uses.
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # An event that references the whole shared file reaches its root, not the definitions nothing selects.
        shared.write_text(shared.read_text().replace("$defs:\n", "type: string\nminLength: 1\n$defs:\n", 1))
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("order_id: {$ref: ../_shared.schema.yaml#/$defs/order_id}",
                                                   "order_id: {$ref: ../_shared.schema.yaml}"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # Once an event reaches the definition, each name fails once, where it is written.
        event.write_text(event.read_text() + "  featured: {$ref: ../_shared.schema.yaml#/$defs/product}\n"
                         "  gift: {$ref: '#/$defs/gift'}\n$defs:\n  gift: {$ref: ../_shared.schema.yaml#/$defs/product}\n")
        result = self.check("--json")
        self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"], [
            ("SL-EVT-007", "events/_shared.schema.yaml", "/$defs/product/properties/product-id"),
            ("SL-EVT-007", "events/_shared.schema.yaml", "/$defs/product/properties/$name")])

    def test_a_property_name_is_reported_where_it_is_written(self):
        self.example()
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text().replace("order_id: {type: string, minLength: 1}",
                                                     "order_id: {type: string, minLength: 1, properties: {bad/name: {}}}"))
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("additionalProperties: true",
                                                   "additionalProperties: true\n$defs:\n  unused: {properties: {Bad: {}}}"))
        result = self.check("--json")
        self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"], [
            ("SL-EVT-007", "events/commerce/order.placed.v1.schema.yaml", "/$defs/unused/properties/Bad"),
            ("SL-EVT-007", "events/_shared.schema.yaml", "/$defs/order_id/properties/bad~1name")])

    def test_an_invalid_shared_definition_is_reported_where_it_stands(self):
        self.example()
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text().replace("order_id: {type: string, minLength: 1}",
                                                     "order_id: {type: string, minLength: -1}"))
        # Once, in the shared schema, not at the event's /properties/order_id where it is inlined.
        result = self.check("--json")
        self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"],
                         [("SL-EVT-002", "events/_shared.schema.yaml", "/$defs/order_id/minLength")])
        # A shared file of its own, with a name to escape.
        shared.write_text(shared.read_text().replace("minLength: -1", "minLength: 1"))
        (self.estate / "events/_shared").mkdir()
        (self.estate / "events/_shared/ids.schema.yaml").write_text(
            "$defs:\n  order_id: {type: string, minLength: 1}\n  a/b: {type: string, pattern: '['}\n")
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("order_id: {$ref: ../_shared.schema.yaml#/$defs/order_id}",
                                                   "order_id: {$ref: ../_shared/ids.schema.yaml#/$defs/order_id}"))
        result = self.check("--json")
        self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"],
                         [("SL-EVT-002", "events/_shared/ids.schema.yaml", "/$defs/a~1b/pattern")])

    def test_unused_bad_shared_definition_preserves_other_findings(self):
        self.example()
        commit(self.estate)
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text() + "  unused_bad: {type: string, minLength: -1}\n")
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        original = event.read_text()
        event.write_text(re.sub(r"(?m)^  shipping_minor:.*\n", "", original)
                         .replace("title: commerce.order.placed", "title: wrong")
                         .replace("producer: component:commerce/checkout", "producer: component:commerce/missing"))
        result = self.check("--json")
        diagnostics = json.loads(result.stdout)
        self.assertIn(("SL-EVT-002", "/$defs/unused_bad/minLength"),
                      [(d["code"], d["path"]) for d in diagnostics if d["file"] == str(shared.relative_to(self.estate))])
        self.assertTrue({"SL-EVT-003", "SL-EVT-008", "SL-REF-004", "SL-EVO-001", "SL-SNK-015"}
                        <= {d["code"] for d in diagnostics}, diagnostics)

    def test_an_invalid_inlined_schema_always_fails(self):
        self.example()
        name = "events/commerce/order.placed.v1.schema.yaml"
        (self.estate / "events/_shared").mkdir()
        (self.estate / "events/_shared/.ids.schema.yaml").write_text("$defs:\n  order_id: {type: string, minLength: -1}\n")
        event = self.estate / name
        event.write_text(event.read_text().replace("../_shared.schema.yaml#/$defs/order_id",
                                                   "../_shared/.ids.schema.yaml#/$defs/order_id"))
        (self.estate / "events/fixtures/commerce/order.placed.v1/basic.json").write_text("{}\n")
        # Every check skips a dotfile, so no schema may refer to one: it would be inlined but never checked itself.
        result = self.check("--json")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([(d["code"], d["file"], d["path"]) for d in json.loads(result.stdout) if d["severity"] == "error"],
                         [("SL-EVT-012", name, "/properties/order_id/$ref")])
        # Should an inlined schema break the metaschema where no file as written does, the schema still fails.
        event.write_text(event.read_text().replace("../_shared/.ids.schema.yaml#/$defs/order_id",
                                                   "../_shared.schema.yaml#/$defs/order_id"))
        shared = self.estate / "events/_shared.schema.yaml"
        shared.write_text(shared.read_text().replace("minLength: 1}", "minLength: 1, additionalItems: 7}", 1))
        event.write_text(event.read_text().replace("https://json-schema.org/draft/2020-12/schema",
                                                   "http://json-schema.org/draft-07/schema#"))
        result = self.check("--json")
        errors = [d for d in json.loads(result.stdout) if d["severity"] == "error"]
        self.assertEqual([(d["code"], d["file"]) for d in errors], [("SL-EVT-002", name)])
        self.assertIn("/properties/order_id/additionalItems once its $refs are inlined", errors[0]["message"])

    def test_missing_contract_id_preserves_column_reference_and_history_checks(self):
        self.example()
        commit(self.estate)
        contract = self.estate / "contracts/commerce/orders.odcs.yaml"
        contract.write_text(contract.read_text().replace("id: dataset:commerce/orders\n", "")
                            .replace("property: personalData, value: indirect", "property: personalData, value: none", 1)
                            .replace("property: personalData, value: none", "property: personalData, value: bogus", 1)
                            .replace("value: \"event:commerce/order.placed\"", "value: \"event:commerce/order.missing\""))
        result = self.check("--json")
        self.assertEqual([d["code"] for d in json.loads(result.stdout) if d["severity"] == "error"],
                         ["SL-CON-001", "SL-CON-005", "SL-EVO-010", "SL-SNK-019", "SL-REF-004"])

    def test_cedar_users_and_columns_are_references_and_users_are_entities(self):
        self.example()
        with (self.estate / "org/catalog-info.yaml").open("a") as catalog:
            catalog.write("---\napiVersion: backstage.io/v1alpha1\nkind: User\nmetadata: {namespace: default, name: jane-doe}\n"
                          "spec: {memberOf: [group:default/analytics]}\n")
        policy = self.estate / "policies/commerce.cedar"
        original = policy.read_text()
        policy.write_text(original + '\n@id("commerce.jane_reads_customers")\npermit (\n'
                          '  principal == Acme::User::"user:default/jane-doe",\n  action == Acme::Action::"query",\n'
                          '  resource == Acme::Column::"dataset:commerce/orders.customer_id"\n);\n')
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        result = cli("index", "--cedar", "--root", str(self.estate), cwd=self.tmp)
        self.assertIn({"uid": {"type": "Acme::User", "id": "user:default/jane-doe"}, "attrs": {},
                       "parents": [{"type": "Acme::Group", "id": "group:default/analytics"}]}, json.loads(result.stdout))
        policy.write_text(policy.read_text().replace("jane-doe", "jane-do").replace("orders.customer_id", "orders.customer"))
        self.assertEqual(self.errors(self.check()), [
            "policies/commerce.cedar:policy[2].Column: dangling reference dataset:commerce/orders.customer",
            "policies/commerce.cedar:policy[2].User: dangling reference user:default/jane-do"])
        # A user's groups are references too.
        policy.write_text(original)
        catalog = self.estate / "org/catalog-info.yaml"
        catalog.write_text(catalog.read_text().replace("memberOf: [group:default/analytics]", "memberOf: [group:default/gone]"))
        self.assertEqual(self.errors(self.check()), [
            "org/catalog-info.yaml:doc[6].spec.memberOf[0]: dangling reference group:default/gone"])

    def test_personal_data_takes_three_labels_and_missing_is_unassessed(self):
        self.example()
        # A column without a label is unassessed in Cedar and in the export, never none.
        result = cli("index", "--cedar", "--root", str(self.estate), cwd=self.tmp)
        labels = {entity["uid"]["id"].rsplit(".", 1)[1]: entity["attrs"]["personalData"]
                  for entity in json.loads(result.stdout) if entity["uid"]["type"] == "Acme::Column"}
        self.assertEqual((labels["order_id"], labels["customer_id"], labels["status"]), ("none", "indirect", "unassessed"))
        found, exported = self.checked()
        self.assertEqual(found, [])
        self.assertEqual(exported["definitions"]["dataset:commerce/orders"]["columns"]["status"]["personalData"], "unassessed")
        # Event labels are checked wherever a property applies, through nesting and composition keywords.
        name = "events/commerce/order.placed.v1.schema.yaml"
        event = self.estate / name
        event.write_text(event.read_text().replace("format: date-time}", "format: date-time, x-personal-data: pii}")
                         .replace("sku: {type: string, minLength: 1, x-personal-data: none}",
                                  "sku: {type: string, minLength: 1, x-personal-data: Direct}")
                         .replace("additionalProperties: true\n", "additionalProperties: true\nallOf:\n"
                                  "  - anyOf: [{properties: {coupon: {x-personal-data: true}}}]\n"
                                  "  - oneOf: [{properties: {email: {x-personal-data: [direct]}}}, false]\n"))
        contract = self.estate / "contracts/commerce/orders.odcs.yaml"
        contract.write_text(contract.read_text()
                            .replace("[{property: personalData, value: indirect, vendor: acme}]",
                                     "[{property: personalData, value: indirect, vendor: acme}, {property: personalData, value: none}]")
                            .replace("required: true,\n         customProperties: [{property: personalData, value: none, vendor: acme}]}\n"
                                     "      - {name: customer_id",
                                     "required: true,\n         customProperties: [{property: personalData, value: pii}]}\n"
                                     "      - {name: customer_id")
                            .replace("{name: status, logicalType: string, physicalType: STRING, required: true}",
                                     "{name: status, logicalType: string, physicalType: STRING, required: true,\n"
                                     "         customProperties: [{property: personalData, value: {level: direct}}]}"))
        result = self.check("--json")
        self.assertEqual([(d["code"], d["file"], d["path"], d["message"]) for d in json.loads(result.stdout)
                          if d["severity"] == "error"], [
            ("SL-CON-005", "contracts/commerce/orders.odcs.yaml", "schema[0].properties[0].customProperties[0].value",
             "personalData must be none, indirect or direct"),
            ("SL-CON-005", "contracts/commerce/orders.odcs.yaml", "schema[0].properties[1].customProperties[1]",
             "repeats personalData; a property takes one label"),
            ("SL-CON-005", "contracts/commerce/orders.odcs.yaml", "schema[0].properties[6].customProperties[0].value",
             "personalData must be none, indirect or direct"),
            *(("SL-EVT-015", name, at, "x-personal-data must be none, indirect or direct") for at in (
                "/properties/placed_at/x-personal-data", "/properties/items/items/properties/sku/x-personal-data",
                "/allOf/0/anyOf/0/properties/coupon/x-personal-data", "/allOf/1/oneOf/0/properties/email/x-personal-data")),
            # A column labelled twice has no label to hold the property to.
            ("SL-SNK-019", "sinks/bigquery.yaml", "mappings[0].fields[1]", "bigquery lands 'customer_id', labelled indirect, "
             "in column 'customer_id' of dataset:commerce/orders, which is unassessed, without a personalData label")])
        self.assertNotIn("pii", result.stdout + result.stderr)

    def test_a_nested_odcs_property_takes_one_label_too(self):
        self.example()
        contract = self.estate / "contracts/commerce/orders.odcs.yaml"
        contract.write_text(contract.read_text().replace("    quality:\n", (
            "      - name: payload\n        logicalType: object\n        physicalType: JSON\n        properties:\n"
            "          - name: email\n            logicalType: string\n            customProperties:\n"
            "              - {property: personalData, value: EXAMPLE_ONLY}\n"
            "              - {property: personalData, value: none}\n"
            "      - name: tags\n        logicalType: array\n        physicalType: ARRAY<STRING>\n"
            "        items: {logicalType: string, customProperties: [{property: personalData, value: [direct]}]}\n"
            "    quality:\n")))
        # An object's properties and an array's items are checked where they are declared; the value is not printed.
        result = self.check("--json")
        self.assertEqual([(d["code"], d["path"], d["message"]) for d in json.loads(result.stdout)
                          if d["severity"] == "error"], [
            ("SL-CON-005", "schema[0].properties[8].properties[0].customProperties[1]",
             "repeats personalData; a property takes one label"),
            ("SL-CON-005", "schema[0].properties[8].properties[0].customProperties[0].value",
             "personalData must be none, indirect or direct"),
            ("SL-CON-005", "schema[0].properties[9].items.customProperties[0].value",
             "personalData must be none, indirect or direct")])
        self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)
        # Valid nested labels pass; only the column's own label is exported.
        contract.write_text(contract.read_text().replace("value: EXAMPLE_ONLY}", "value: direct}")
                            .replace("              - {property: personalData, value: none}\n", "")
                            .replace("value: [direct]", "value: direct"))
        found, exported = self.checked()
        self.assertEqual(found, [])
        self.assertEqual(exported["definitions"]["dataset:commerce/orders"]["columns"]["payload"]["personalData"],
                         "unassessed")

    def test_a_cedar_action_may_sit_at_the_schema_root(self):
        self.example()
        schema = self.estate / "policies/schema.cedarschema"
        text = schema.read_text()
        action = text.index('  action "query"')
        schema.write_text(text[:action].rstrip() + "\n}\n\n" + 'action "query" appliesTo {\n'
                          "  principal: [Acme::User],\n  resource: [Acme::Dataset, Acme::Column],\n  context: {},\n};\n")
        policy = self.estate / "policies/commerce.cedar"
        policy.write_text(policy.read_text().replace("Acme::Action::", "Action::"))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        if shutil.which("cedar"):
            validated = subprocess.run(["cedar", "validate", "--schema", str(schema), "--policies", str(policy)],
                                       capture_output=True, text=True)
            self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)

    def test_no_diagnostic_prints_an_absolute_local_path(self):
        local = str(self.tmp.resolve())
        outputs = [self.check().stderr, cli("check", "--root", "missing", cwd=self.tmp).stderr,
                   cli("agents", "install", "--repo", ".", "--check", cwd=self.estate).stdout]
        # An absolute --repo, and a link to an absolute path outside the repository.
        outside = self.tmp / "outside.md"
        shutil.move(self.estate / "AGENTS.md", outside)
        (self.estate / "AGENTS.md").symlink_to(outside)
        outside.write_text("# Changed\n")
        result = cli("agents", "install", "--repo", str(self.estate), "--check", cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        outputs.append(result.stdout + result.stderr)
        (self.estate / "AGENTS.md").unlink()
        shutil.move(outside, self.estate / "AGENTS.md")
        # An estate in a subdirectory of a repository whose base predates it: the ref and the repository path.
        git(self.estate, "init", "-q")
        git(self.estate, "commit", "-q", "--allow-empty", "-m", "before the estate")
        nested = self.tmp / "repo"
        self.estate.rename(nested)
        self.estate = nested / "data"
        shutil.copytree(EXAMPLE, self.estate)
        commit(nested)
        result = self.check("--base", "HEAD~1")
        self.assertIn("note: SL-GIT-002 HEAD~1 has no data/stringline.yaml; breaking-change checks may compare nothing",
                      result.stderr)
        outputs.append(result.stderr)
        self.assertEqual([output for output in outputs if local in output or str(self.tmp) in output], [])
        self.assertIn("SL-CLI-001 stringline: --root missing is not a directory", outputs[1])
        # An estate named as an argument is named so.
        for command in ("check", "index"):
            result = cli(command, "missing", cwd=self.tmp)
            self.assertIn("stringline: missing is not a directory", result.stdout + result.stderr)
            self.assertNotIn("--root", result.stdout + result.stderr)

    def test_no_tool_reads_a_fixture_payload_or_a_file_outside_the_estate(self):
        self.example()
        name = "events/fixtures/commerce/order.placed.v1/placed.cloudevent.json"
        fixture = self.estate / name
        fixture.write_text(json.dumps(json.loads(fixture.read_text()) | {"data_base64": "U0VDUkVU", "time": "SECRET"}))
        # check validates the envelope, naming the rule and the place, never the value.
        result = self.check()
        self.assertEqual(sorted(self.errors(result)), [
            f'{name}: $.time: fails format: "date-time"',
            f"{name}: $: fails not: The data and data_base64 members are mutually exclusive."])
        self.assertNotIn("SECRET", result.stderr)
        # A stand-in for each validator prints every file it is handed.
        tool = self.tmp / "tool"
        script(tool, '#!/bin/sh\nfor arg; do if [ -f "$arg" ]; then cat "$arg"; fi; done\nexit 1\n')
        tools = [f"{variable}={tool}" for variable in ("VACUUM", "DATACONTRACT", "OASDIFF")]
        result = self.make("check", *tools)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("U0VDUkVU", result.stdout + result.stderr)
        # A file that resolves outside the estate fails its step before any tool reads it.
        outside = self.tmp / "outside.yaml"
        outside.write_text("type: SENTINEL\n")
        for target, link in (("stringline", "events/_shared/linked.schema.yaml"), ("stringline", "sinks/linked.yaml"),
                             ("contracts", "contracts/commerce/linked.odcs.yaml"),
                             ("semantic", "semantic/linked.ossie.yaml"), ("semantic", "semantic/linked.ontology.yaml"),
                             ("semantic", "semantic/linked.mapping.yaml"), ("policy", "policies/linked.cedar"),
                             ("openapi", "services/linked/openapi.yaml")):
            with self.subTest(link):
                path = self.estate / link
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(outside)
                result = self.make("check", *tools, f"OSSIE={tool}", f"CEDAR={tool}")
                path.unlink()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertNotIn("SENTINEL", result.stdout + result.stderr)
                self.assertIn(link, result.stderr)
                self.assertIn("outside the estate", result.stderr)
        # So does a file a step always reads, once a tool would read it.
        for target, link in (("policy", "policies/schema.cedarschema"), ("agent-map", "AGENTS.md")):
            with self.subTest(link):
                path = self.estate / link
                kept = path.read_bytes()
                path.unlink()
                path.symlink_to(outside)
                result = self.make("check", *tools, f"OSSIE={tool}", f"CEDAR={tool}")
                path.unlink()
                path.write_bytes(kept)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertNotIn("SENTINEL", result.stdout + result.stderr)
                self.assertIn(f"{link}: resolves outside the estate", result.stderr)

    def test_payload_diagnostics_name_the_rule_not_the_value(self):
        self.example()
        secret = "jane@example.com"
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("placed_at: {type: string, format: date-time}",
                                                   "placed_at: {anyOf: [{type: string, format: date-time}, {type: integer}]}"))
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        data = json.loads(fixture.read_text())
        data |= {"placed_at": secret, "currency": secret, "net_minor": secret, secret: 1}
        del data["order_id"]
        data["items"][0]["quantity"] = 0
        fixture.write_text(json.dumps(data))
        event.write_text(event.read_text().replace("additionalProperties: true", "additionalProperties: false"))
        result = self.check()
        self.assertNotIn(secret.split("@")[0], result.stderr.replace(f"'{secret}' was unexpected", ""))
        at = "events/fixtures/commerce/order.placed.v1/basic.json"
        self.assertEqual(self.errors(result), [
            f"{at}: $: 'order_id' is a required property",
            f"{at}: $: Additional properties are not allowed ('{secret}' was unexpected)",
            f"{at}: $.currency: fails pattern: \"^[A-Z]{{3}}$\"",
            f"{at}: $.net_minor: fails type: \"integer\"",
            f"{at}: $.placed_at: fails anyOf",
            f"{at}: $.items[0].quantity: fails minimum: 1"])

    def test_a_plain_date_in_a_schema_is_a_string(self):
        # JSON has no date: a payload carries one as a string, which a plain YAML date in the schema matches.
        self.example()
        event = self.estate / "events/commerce/order.placed.v1.schema.yaml"
        event.write_text(event.read_text().replace("placed_at: {type: string, format: date-time}",
                                                   "placed_at: {type: string, format: date-time}\n  terms: {const: 2026-01-01}"))
        fixture = self.estate / "events/fixtures/commerce/order.placed.v1/basic.json"
        data = json.loads(fixture.read_text())
        fixture.write_text(json.dumps(data | {"terms": "2026-01-01"}))
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        fixture.write_text(json.dumps(data | {"terms": "2026-01-02"}))
        self.assertEqual(self.errors(self.check()), [
            'events/fixtures/commerce/order.placed.v1/basic.json: $.terms: fails const: "2026-01-01"'])
        # A date tagged as one is no JSON value, and still names the rule.
        event.write_text(event.read_text().replace("{const: 2026-01-01}", "{const: !!timestamp 2026-01-01}"))
        self.assertEqual(self.errors(self.check()), [
            'events/fixtures/commerce/order.placed.v1/basic.json: $.terms: fails const: "2026-01-01"'])

    def test_update_refuses_a_manifest_without_a_repository_mode(self):
        manifest = self.estate / "stringline.yaml"
        manifest.write_text(f'stringline: "{PIN}"\nuses: [{{event: "event:shop/order.placed", major: 1}}]\n')
        (self.estate / "Makefile").write_text("app:\n\t@echo build\n")
        for name in ("stringline.yml", "stringline-check.yml", "stringline-sync.yml"):
            (self.estate / ".github/workflows" / name).write_text(f"# local {name}\n")
        before = snapshot(self.estate)
        result = cli("init", "--update", cwd=self.estate)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("org: for an estate or estate: for a linked repository", result.stderr)
        self.assertEqual(snapshot(self.estate), before)

    def test_update_repairs_makefile_with_current_shared_skills(self):
        shared = self.tmp / "shared-skills"
        (self.estate / ".agents/skills").rename(shared)
        (self.estate / ".agents/skills").symlink_to(shared, target_is_directory=True)
        claude = self.estate / ".claude" / agents.SKILL
        claude.unlink()
        claude.symlink_to(shared / "stringline/SKILL.md")
        shared_skill = shared / "stringline/SKILL.md"
        shared_skill.write_bytes(agents.skill().replace(b"\n", b"\r\n"))
        original = snapshot(shared)
        makefile = self.estate / "Makefile"
        generated = makefile.read_bytes()
        makefile.write_bytes(b"# stale\n")
        result = cli("init", "--update", cwd=self.estate)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(makefile.read_bytes(), generated)
        self.assertEqual((self.estate / ".agents/skills").readlink(), shared)
        self.assertEqual(claude.readlink(), shared_skill)
        self.assertEqual(snapshot(shared), original)

    def test_update_preserves_comments_and_indentation_before_a_next_line_pin(self):
        manifest = self.estate / "stringline.yaml"
        old = b"stringline: # release\r\n  # preserve this\r\n  '0.1' # also this\r\norg: acme\r\n"
        manifest.write_bytes(old)
        result = cli("init", "--update", cwd=self.estate)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(manifest.read_bytes(), old.replace(b"'0.1'", f'"{PIN}"'.encode()))
        # YAML aliases resolve to the source scalar. That source must remain unchanged.
        manifest.write_text('other: &previous "0.1"\nstringline:\n  *previous\norg: acme\n')
        before = snapshot(self.estate)
        result = cli("init", "--update", cwd=self.estate)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(snapshot(self.estate), before)

    def test_update_refreshes_the_repository_workflow_for_a_nested_estate(self):
        git(self.tmp, "init", "-q")
        (self.tmp / "CODEOWNERS").write_text("* @acme/team\n")
        workflow = self.tmp / ".github/workflows/stringline.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("# custom workflow\n")
        manifest = self.estate / "stringline.yaml"
        old = b"org: acme\r\nexternal: {}\r\n'stringline': '0.1' # keep this\r\n"
        manifest.write_bytes(old)
        result = cli("init", "--update", "estate", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(manifest.read_bytes(), old.replace(b"'0.1'", f'"{PIN}"'.encode()))
        self.assertIn('working-directory: "estate"', workflow.read_text())
        self.assertNotIn("# custom workflow", workflow.read_text())
        self.assertEqual(cli("check", "--full", "--json", "estate", cwd=self.tmp).returncode, 0)
        workflow.write_text("# local customization\n")
        result = cli("check", "--full", "--json", "estate", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([(d["file"], d["severity"]) for d in json.loads(result.stdout)
                          if d["code"] == "SL-TPL-002"], [("../.github/workflows/stringline.yml", "warning")])

    def test_update_leaves_files_untouched_when_a_managed_destination_is_a_link(self):
        self.pin('stringline: "0.1"')
        before = (self.estate / "stringline.yaml").read_bytes()
        makefile = self.estate / "Makefile"
        makefile.write_bytes(b"old Makefile\n")
        other = self.tmp / "elsewhere.md"
        other.write_bytes(b"other file\n")
        skill = self.estate / ".claude" / agents.SKILL
        skill.unlink()
        skill.symlink_to(other)
        result = cli("init", "--update", cwd=self.estate)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("is a symlink", result.stderr)
        self.assertTrue(skill.is_symlink())
        self.assertEqual(other.read_bytes(), b"other file\n")
        self.assertEqual(makefile.read_bytes(), b"old Makefile\n")
        self.assertEqual((self.estate / "stringline.yaml").read_bytes(), before)

    def test_init_takes_org_from_the_flag_or_the_github_origin(self):
        # init never rewrites an existing stringline.yaml, so a rerun with --org would change nothing.
        unset = "next: set org in stringline.yaml, configure a reviewer in CODEOWNERS, then run make check in "
        self.assertEqual(cli("init", str(self.tmp / "plain"), cwd=self.tmp).stdout.splitlines()[-1], unset + str(self.tmp / "plain"))
        result = cli("init", "flagged", "--org", "acme-labs", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('\norg: "acme-labs"\n', (self.tmp / "flagged/stringline.yaml").read_text())
        self.assertEqual(result.stdout.splitlines()[-1], "next: configure a reviewer in CODEOWNERS, then run make check in flagged")
        result = cli("check", "flagged", cwd=self.tmp)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SL-OWN-004 Makefile:", result.stderr)
        (self.tmp / "flagged/CODEOWNERS").write_text("* @acme-labs/platform\n")
        self.assertEqual(cli("check", "flagged", cwd=self.tmp).returncode, 0)
        result = cli("init", "bad", "--org", "Acme_Labs", cwd=self.tmp)
        self.assertEqual((result.returncode, (self.tmp / "bad").exists()), (1, False))
        self.assertIn("--org must be a GitHub organization handle", result.stderr)
        # In a clone, the owner of a GitHub origin, lowercased; the URL, which may hold a token, is never printed.
        clone = self.tmp / "clone"
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        # A port is no owner, nor is an owner with no repository after it.
        for url, org in (("https://x-access-token:s3cret@github.com/Acme-Labs/data.git", "acme-labs"),
                         ("git@github.com:acme/data.git", "acme"), ("ssh://git@github.com/acme/data", "acme"),
                         ("ssh://git@github.com:22/acme/data.git", "acme"), ("https://github.com:443/acme/data.git", "acme"),
                         ("https://x-access-token:s3cret@github.com:443/acme/data", "acme"),
                         ("https://github.com/acme/", ""), ("https://github.com/acme", ""),
                         ("https://gitlab.com/acme/data.git", ""), ("https://github.com.example.invalid/acme/data", "")):
            with self.subTest(url):
                subprocess.run(["git", "-C", str(clone), "remote", "remove", "origin"], capture_output=True)
                git(clone, "remote", "add", "origin", url)
                shutil.rmtree(clone / "estate", ignore_errors=True)
                result = cli("init", str(clone / "estate"), cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'\norg: "{org}"\n', (clone / "estate/stringline.yaml").read_text())
                self.assertNotIn("s3cret", result.stdout + result.stderr)
                # The handle init took is printed for review; a personal owner's login is no organization.
                inferred = f"init: org {org}, the owner of the GitHub origin remote; check it in stringline.yaml"
                self.assertEqual(inferred in result.stdout.splitlines(), bool(org))
                guidance = ("configure a reviewer in the repository's CODEOWNERS for /estate/, CODEOWNERS itself, "
                            "and /.github/workflows/stringline.yml (or use a * rule)")
                set_org = "" if org else "set org in stringline.yaml, "
                self.assertIn(f"next: {set_org}{guidance}, then run make check in {clone / 'estate'}", result.stdout.splitlines())

    def test_check_and_index_take_the_estate_as_an_argument(self):
        for args in (["check", "estate"], ["check", "estate", "--json"], ["index", "estate"], ["check", "--root", "estate"]):
            with self.subTest(args):
                result = cli(*args, cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stderr)
        result = cli("check", "estate", "--root", "estate", cwd=self.tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("name the estate as DIR or --root, not both", result.stderr)

    def test_codeowners_take_a_star_fallback(self):
        self.example()
        codeowners = self.estate / "CODEOWNERS"
        codeowners.write_text("* @acme/commerce\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        # The last matching rule wins, as on GitHub.
        codeowners.write_text("/org/catalog-info.yaml @acme/commerce\n* @acme/analytics\n")
        self.assertEqual(self.errors(self.check()), [
            "org/catalog-info.yaml: CODEOWNERS expected @acme/commerce",
            "services/commerce.checkout/catalog-info.yaml: CODEOWNERS expected @acme/commerce"])
        codeowners.write_text("* @acme/commerce\n*.yaml @acme/commerce\n")
        self.assertEqual(self.errors(self.check()), ["CODEOWNERS: unsupported pattern *.yaml"])

    def test_codeowners_must_be_under_three_megabytes(self):
        self.example()
        owners = self.estate / ".github/CODEOWNERS"
        owners.parent.mkdir(exist_ok=True)
        rule = b"* @acme/commerce\n"
        owners.write_bytes(rule + b"#" * (2_999_999 - len(rule)))
        self.assertEqual(self.check().returncode, 0)
        with owners.open("ab") as file:
            file.write(b"#")
        result = self.check("--json")
        self.assertEqual(result.returncode, 1)
        self.assertIn(("SL-OWN-004", "Makefile"), {(d["code"], d["file"]) for d in json.loads(result.stdout)})

    def test_an_estate_in_a_subdirectory(self):
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text("vendor/\n")
        result = cli("init", "repo/data", "--org", "acme", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        # GitHub runs workflows and reads CODEOWNERS at the repository root only.
        self.assertIn("added ../.github/workflows/stringline.yml", lines)
        self.assertEqual([(repo / "data" / name).exists() for name in (".github", "CODEOWNERS")], [False, False])
        workflow = yaml.safe_load((repo / ".github/workflows/stringline.yml").read_text())
        self.assertEqual(workflow["jobs"]["check"]["defaults"], {"run": {"working-directory": "data"}})
        # Any directory name stays one YAML string.
        odd = 'a"b\\c: #d'
        result = cli("init", f"repo/{odd}", "--org", "acme", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        workflow = yaml.safe_load((repo / ".github/workflows/stringline.yml").read_text())
        self.assertEqual(workflow["jobs"]["check"]["defaults"], {"run": {"working-directory": "data"}})  # kept
        (repo / ".github/workflows/stringline.yml").unlink()
        self.assertEqual(cli("init", f"repo/{odd}", "--org", "acme", cwd=self.tmp).returncode, 0)
        workflow = yaml.safe_load((repo / ".github/workflows/stringline.yml").read_text())
        self.assertEqual(workflow["jobs"]["check"]["defaults"], {"run": {"working-directory": odd}})
        shutil.rmtree(repo / odd)
        (repo / ".github/workflows/stringline.yml").unlink()
        self.assertEqual(cli("init", "repo/data", "--org", "acme", cwd=self.tmp).returncode, 0)
        self.assertEqual(lines[-2:], ["next: configure a reviewer in the repository's CODEOWNERS for /data/, "
                                      "CODEOWNERS itself, and /.github/workflows/stringline.yml (or use a * rule), "
                                      "then run make check in repo/data",
                                      "next: run `stringline agents install --repo repo` so agents at the repository root "
                                      "find the skill"])
        # The estate's .gitignore takes back vendor/, which holds a vendored core.
        (repo / "data/vendor").mkdir()
        (repo / "data/vendor/stringline.whl").write_text("wheel\n")
        ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "data/vendor/stringline.whl"])
        self.assertEqual(ignored.returncode, 1)
        # check reads the repository's CODEOWNERS, its rules anchored at the root; rules outside the estate are left alone.
        shutil.copytree(EXAMPLE, repo / "data", dirs_exist_ok=True)
        rules = (repo / "data/CODEOWNERS").read_text().replace("\n/", "\n/data/").replace("/org/", "/data/org/", 1)
        (repo / "data/CODEOWNERS").unlink()
        (repo / ".github/CODEOWNERS").write_text("/src/**/*.ts @acme/web\n/.github/ @acme/commerce\n" + rules)
        result = cli("check", "repo/data", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        (repo / ".github/CODEOWNERS").write_text("/.github/ @acme/commerce\n/data/services/ @acme/other\n"
                                                 + rules.replace("/data/services/", "/services/"))
        self.assertEqual(self.errors(cli("check", "repo/data", cwd=self.tmp)), [
            "services/commerce.checkout/catalog-info.yaml: CODEOWNERS expected @acme/commerce"])

    def test_a_subdirectory_estate_follows_the_repositorys_effective_codeowners(self):
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        shutil.copytree(EXAMPLE, repo / "hubs/data")
        own = repo / "hubs/data/CODEOWNERS"
        # A local fallback can pass the catalog comparison without providing GitHub coverage.
        result = cli("check", "repo/hubs/data", cwd=self.tmp)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SL-OWN-004 Makefile:", result.stderr)
        self.assertNotIn("SL-OWN-002", result.stderr)
        # A repository file is the one GitHub reads; the estate's own file cannot mask it.
        (repo / ".github").mkdir()
        (repo / ".github/CODEOWNERS").write_text("* @acme/analytics\n")
        self.assertIn("org/catalog-info.yaml: CODEOWNERS expected @acme/commerce", self.errors(cli("check", "repo/hubs/data", cwd=self.tmp)))
        own.unlink()
        (repo / ".github/CODEOWNERS").write_text("* @acme/commerce\n")
        result = cli("check", "repo/hubs/data", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A rule for a directory above the estate covers its files, and the last matching rule wins.
        for rule in ("/hubs/ @acme/other", "/hubs @acme/other", "/hubs/data/ @acme/other"):
            (repo / ".github/CODEOWNERS").write_text(f"* @acme/commerce\n{rule}\n")
            self.assertEqual(self.errors(cli("check", "repo/hubs/data", cwd=self.tmp)), [
                "org/catalog-info.yaml: CODEOWNERS expected @acme/commerce",
                "services/commerce.checkout/catalog-info.yaml: CODEOWNERS expected @acme/commerce"], rule)
        # Rules for elsewhere in the repository are left alone, whatever their pattern.
        (repo / ".github/CODEOWNERS").write_text("* @acme/commerce\n/hubs/web/ @acme/other\n/hub/ @acme/other\n"
                                                 "/src/**/*.ts @acme/web\n/*.md @acme/docs\n/hubs/*-archive/** @acme/other\n"
                                                 "/hubs/old**/ @acme/other\n/docs**/ @acme/docs\n")
        result = cli("check", "repo/hubs/data", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A wildcard that could reach the estate is a rule Stringline cannot read, not one to skip.
        for rule in ("/hubs/** @acme/other", "/hu*/ @acme/other", "/hub**/ @acme/other", "/hubs/data/*.yaml @acme/other"):
            (repo / ".github/CODEOWNERS").write_text(f"* @acme/commerce\n{rule}\n")
            result = cli("check", "repo/hubs/data", cwd=self.tmp)
            self.assertEqual(result.returncode, 1, rule)
            self.assertIn(f"unsupported pattern {rule.split()[0]}", result.stderr, rule)


class Federation(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE"), "requires file flags")
    def test_export_leaves_the_entire_destination_when_an_obsolete_file_is_immutable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(EXAMPLE, root / "estate")
            destination = root / "out"
            events = destination / federation.EVENTS
            obsolete = events / "obsolete/old.json"
            schema = events / "commerce/order.placed.v1.schema.json"
            for path, data in ((obsolete, "keep\n"), (schema, "{}\n"), (destination / ".keep", "hidden\n")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data)
            try:
                os.chflags(obsolete, stat.UF_IMMUTABLE)
            except OSError as error:
                if error.errno in {errno.ENOSYS, errno.ENOTSUP}:
                    self.skipTest("fixture filesystem does not support immutable flags")
                raise
            try:
                before = snapshot(destination)
                result = cli("export", "--root", "estate", "--to", "out", cwd=root)
                self.assertEqual(snapshot(destination), before)
                self.assertTrue(obsolete.stat().st_flags & stat.UF_IMMUTABLE)
                self.assertEqual(result.returncode, 1)
                self.assertIn("SL-LOCK-007 out/stringline/events/obsolete/old.json: cannot be removed", result.stderr)
            finally:
                for path in destination.rglob("old.json"):
                    os.chflags(path, 0)

    def test_remote_identity_compares_repository_paths_across_transports(self):
        identity = federation.remote_identity
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "repo name.git"
            self.assertEqual(identity(str(local)), identity(local.as_uri()))
        https = "https://git.example/Team/App"
        self.assertEqual(identity(https), identity("git@git.example:Team/App.git"))
        self.assertEqual(identity(https), identity("ssh://git@git.example:22/Team/App.git"))
        self.assertEqual(identity(https), identity("https://git.example:443/Team/App.git"))
        self.assertNotEqual(identity(https), identity("git@git.example:team/App.git"))
        self.assertNotEqual(identity(https), identity("ssh://git@git.example:2222/Team/App.git"))
        self.assertEqual(identity("https://github.com/acme/app"), identity("git@github.com:Acme/App.git"))

    def test_export_restores_the_original_tree_if_the_publish_rename_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            events = root / federation.EVENTS
            events.mkdir(parents=True)
            (events / "obsolete.json").write_text("old\n")
            contracts = root / federation.CONTRACTS
            contracts.mkdir()
            (contracts / "obsolete.yaml").write_text("old contract\n")
            before, rename = snapshot(root), os.rename
            failed = []

            def refuse(source, destination):
                if Path(source).name == "next" and destination == contracts:
                    self.assertFalse(contracts.exists())
                    self.assertFalse((events / "obsolete.json").exists())
                    self.assertEqual((Path(source).with_name("previous") / "obsolete.yaml").read_text(), "old contract\n")
                    failed.append(True)
                    raise PermissionError(errno.EACCES, "Permission denied")
                return rename(source, destination)

            with mock.patch.object(federation.os, "rename", side_effect=refuse):
                found = federation.export_files(checker.Estate(Path.cwd()), {"definitions": {}}, {}, root, Path("out"), False)
            self.assertEqual(failed, [True])
            self.assertEqual([(d.code, d.file) for d in found], [("SL-LOCK-007", "out/stringline/contracts")])
            self.assertEqual(snapshot(root), before)

    def test_export_attempts_each_restore_and_names_each_remaining_backup(self):
        for fail_events in (False, True):
            with self.subTest(fail_events=fail_events), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                events, contracts = root / federation.EVENTS, root / federation.CONTRACTS
                for tree in (events, contracts):
                    tree.mkdir(parents=True)
                    (tree / "old").write_text(tree.name)
                rename = os.rename
                backups = {}

                def refuse(source, destination):
                    if destination == contracts and source.name == "next":
                        raise OSError(errno.ENOSPC, "No space left on device")
                    if source.name == "previous" and (destination == contracts or fail_events):
                        backups[destination] = source
                        raise PermissionError(errno.EACCES, "Permission denied")
                    return rename(source, destination)

                with mock.patch.object(federation.os, "rename", side_effect=refuse):
                    found = federation.export_files(checker.Estate(Path.cwd()), {"definitions": {}}, {}, root, Path("out"), False)
                if not fail_events:
                    self.assertEqual((events / "old").read_text(), "events")
                self.assertEqual(set(backups), {contracts, events} if fail_events else {contracts})
                for tree, backup in backups.items():
                    self.assertFalse(tree.exists())
                    self.assertEqual((backup / "old").read_text(), tree.name)
                    self.assertTrue(any(d.code == "SL-LOCK-007" and d.file == str(Path("out") / tree.relative_to(root))
                                        and str(backup) in d.message for d in found), found)
                self.assertTrue(any("No space left on device" in d.message for d in found), found)

    def test_export_reports_a_backup_cleanup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            events = root / federation.EVENTS
            events.mkdir(parents=True)
            (events / "obsolete.json").write_text("old\n")
            rmtree = shutil.rmtree

            def refuse(path, *args, **kwargs):
                if Path(path).name.startswith(".stringline-export-"):
                    self.assertEqual((Path(path) / "0/previous/obsolete.json").read_text(), "old\n")
                    if not kwargs.get("ignore_errors"):
                        raise PermissionError(errno.EACCES, "Permission denied")
                    return
                return rmtree(path, *args, **kwargs)

            with mock.patch.object(federation.shutil, "rmtree", side_effect=refuse):
                found = federation.export_files(checker.Estate(Path.cwd()), {"definitions": {}}, {}, root, Path("out"), False)
            self.assertEqual([(d.code, d.file) for d in found], [("SL-LOCK-007", "out")])
            self.assertIn("cannot clean up staging directory", found[0].message)


class Link(unittest.TestCase):
    """A repository linked to an estate in a temporary Git repository; sync fetches over file://, never the network."""

    EVENT, V1 = "event:commerce/order.placed", "stringline/events/commerce/order.placed.v1.schema.json"
    USES = [{"dataset": "dataset:commerce/orders"}, {"event": "event:commerce/order.placed", "major": 1}]

    def test_sync_refuses_an_oversized_codeowners(self):
        owners = self.source / "CODEOWNERS"
        with owners.open("ab") as file:
            file.write(b"#" * 3_000_000)
        self.link(commit(self.source, "oversized owner file"))
        result = self.sync()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("SL-OWN-004 in Makefile", result.stderr)
        self.assertFalse(self.lock.exists())

    def test_sync_reports_one_routing_warning_per_file(self):
        ontology = self.source / "semantic/commerce.ontology.yaml"
        ontology.write_text(ontology.read_text().replace(
            "  - name: Order\n", "  - name: Order\n    annotations: {x-acme-owner: group:default/commerce}\n", 1))
        with (self.source / "CODEOWNERS").open("a") as owners:
            owners.write("/semantic/commerce.ontology.yaml @acme/platform\n")
        self.link(commit(self.source, "route ontology review to platform"))
        for args in ((), ("--check",)):
            result = self.sync(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr.count("warning: SL-OWN-005"), 1, result.stderr)
            self.assertIn("in semantic/commerce.ontology.yaml", result.stderr)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.addCleanup(os.chdir, Path.cwd())  # run() and in-process checks change it
        self.source, self.app = self.tmp / "estate", self.tmp / "app"
        shutil.copytree(EXAMPLE, self.source)
        self.rev = commit(self.source)
        self.app.mkdir()
        self.uses = self.USES
        self.link(self.rev)

    def link(self, rev=None, estate=None, **extra):
        """Write stringline.yaml pinning rev, with self.uses unless extra sets uses; None leaves a key out."""
        estate = estate or {"url": self.source.as_uri(), "rev": rev}
        self.pinned = rev
        settings = {"stringline": PIN, "estate": estate, "uses": self.uses, **extra}
        (self.app / "stringline.yaml").write_text(yaml.safe_dump({k: v for k, v in settings.items() if v is not None}))

    def run_cli(self, *args, env=None):
        return cli(*args, "--root", str(self.app), cwd=self.tmp, env=env)

    def offline(self, *args):
        """Run check or index with a git on PATH that fails when called, and assert that it never was."""
        stub, called = self.tmp / "no-git", self.tmp / "git-called"
        script(stub / "git", f"#!/bin/sh\ntouch {shlex.quote(str(called))}\nexit 1\n")
        result = self.run_cli(*args, env={"PATH": f"{stub}{os.pathsep}{os.environ['PATH']}"})
        self.assertFalse(called.exists(), f"{args} ran git")
        return result

    def edit(self, path, old, new):
        """Replace old with new in an estate file."""
        file = self.source / path
        self.assertIn(old, file.read_text())
        file.write_text(file.read_text().replace(old, new))

    def major(self, major, edit=lambda text: text):
        """Add event:commerce/order.placed v<major> to the estate, a copy of v1."""
        v1 = self.source / "events/commerce/order.placed.v1.schema.yaml"
        v1.with_name(f"order.placed.v{major}.schema.yaml").write_text(edit(v1.read_text().replace("/v1.json", f"/v{major}.json")))

    def sync(self, *args, env=None):
        return self.run_cli("sync", *args, env=env)

    @property
    def lock(self):
        return self.app / "stringline.lock.json"

    def assertFails(self, result, code, text, returncode=1):
        self.assertEqual(result.returncode, returncode, result.stderr)
        self.assertIn(code, result.stderr)
        self.assertIn(text, result.stderr)

    def test_sync_writes_the_lock_and_a_rerun_changes_nothing(self):
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        # A url may hold a secret: messages name the estate and its commit instead.
        self.assertNotIn(self.source.as_uri(), result.stdout + result.stderr)
        self.assertIn("definitions: 2, sink mappings: 1", result.stdout)
        self.assertIn(f"sync: wrote {self.V1}\nsync: wrote stringline.lock.json", result.stdout)
        with contextlib.chdir(self.source):
            found, _, _, exported = check(checker.Estate(Path.cwd()), None)
        self.assertEqual([d for d in found if d.severity == "error"], [])
        committed = git(self.source, "show", "-s", "--format=%cI", self.rev)
        digest = hashlib.sha256((self.app / self.V1).read_bytes()).hexdigest()
        contract = Path("contracts/commerce/orders.odcs.yaml")
        data = (self.source / contract).read_bytes()
        self.assertEqual((self.app / "stringline" / contract).read_bytes(), data)
        definitions = {"dataset:commerce/orders": exported["definitions"]["dataset:commerce/orders"] |
                       {"sha256": hashlib.sha256(data).hexdigest()},
                       self.EVENT: {"majors": {"1": exported["definitions"][self.EVENT]["majors"]["1"] | {"sha256": digest}}}}
        expected = {"format": 3, "external": {"estate": {"url": self.source.as_uri(), "rev": self.rev, "path": ".",
                                                         "committed": committed, **exported, "definitions": definitions}}}
        written = self.lock.read_bytes()
        self.assertEqual(written, dumps(expected).encode())
        before = snapshot(self.app), self.lock.stat().st_mtime_ns, (self.app / self.V1).stat().st_mtime_ns
        for args in ((), ("--check",)):
            with self.subTest(args):
                result = self.sync(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"estate@{self.rev[:12]}, unchanged", result.stdout)
                self.assertNotIn("wrote", result.stdout)
                self.assertEqual((snapshot(self.app), self.lock.stat().st_mtime_ns,
                                  (self.app / self.V1).stat().st_mtime_ns), before)
        result = self.offline("index")
        self.assertEqual(result.returncode, 0, result.stderr)
        index = json.loads(result.stdout)
        self.assertEqual(sorted(index["definitions"]), sorted(definitions))
        self.assertEqual(index["definitions"]["dataset:commerce/orders"],
                         {"definitions": ["contracts/commerce/orders.odcs.yaml"],
                          "referenced_by": ["stringline.yaml:uses[0]"], "estate": "estate"})
        # check reads the manifest, the lock and the files, whatever --base names.
        for args in (("check",), ("check", "--base", "origin/main")):
            with self.subTest(args):
                result = self.offline(*args)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(result.stdout, f"check: 2 uses resolve at estate@{self.rev[:12]}; "
                                                "code is not compared with the estate\n")
        result = self.offline("check", "--json")
        self.assertEqual((result.returncode, json.loads(result.stdout), result.stderr), (0, [], ""))
        result = self.offline("index", "--cedar")
        self.assertFails(result, "SL-LINK-001", "a linked repository has no Cedar entities", 2)
        self.assertNotIn("verify", result.stdout + result.stderr)

    def test_a_new_commit_needs_sync(self):
        self.sync()
        contract = self.source / "contracts/commerce/orders.odcs.yaml"
        line = ("      - {name: net_minor, logicalType: integer, physicalType: INT64, required: true,\n"
                "         customProperties: [{property: personalData, value: none, vendor: acme}]}\n")
        contract.write_text(contract.read_text().replace(line, line + line.replace("net_minor", "discount_minor")))
        new = commit(self.source, "discount")
        self.link(new)
        for args in (("index",), ("sync", "--check")):
            with self.subTest(args):
                self.assertFails(self.run_cli(*args), "SL-LOCK-004", f"holds estate at estate@{self.rev[:12]}, but "
                                 f"stringline.yaml pins estate@{new[:12]}; run `stringline sync`")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"sync: estate: estate@{new[:12]}, was estate@{self.rev[:12]}\n"
                      "  dataset:commerce/orders: column discount_minor added\n", result.stdout)
        self.assertEqual(self.run_cli("index").returncode, 0)

    def test_sync_check_catches_a_hand_edit(self):
        self.sync()
        original = self.lock.read_text()
        lock = json.loads(original)
        lock["external"]["estate"]["definitions"]["dataset:commerce/orders"]["columns"]["currency"]["personalData"] = "direct"
        self.lock.write_text(dumps(lock))
        # Offline, the edit is a lock in the right shape at the right commit.
        self.assertEqual(self.run_cli("index").returncode, 0)
        result = self.sync("--check")
        self.assertFails(result, "SL-SYNC-004", f"differs from estate at estate@{self.rev[:12]}")
        self.assertIn(f"sync: estate: estate@{self.rev[:12]}\n"
                      "  dataset:commerce/orders: column currency changed\n", result.stdout)
        self.assertEqual(self.lock.read_text(), dumps(lock))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.lock.read_text(), original)
        # --check passes only where sync writes nothing: not a boolean as a number, nor other key order or spacing.
        reordered = {"format": 3, "external": json.loads(original)["external"]}
        for text, summary in ((original.replace('"required": true', '"required": 1', 1),
                               "  dataset:commerce/orders: column currency changed\n"),
                              (json.dumps(reordered, indent=2) + "\n", ", unchanged\n"),
                              (json.dumps(json.loads(original)), ", unchanged\n")):
            with self.subTest(text[:40]):
                self.lock.write_text(text)
                self.assertFails(self.sync("--check"), "SL-SYNC-004", "run `stringline sync`")
                self.assertEqual(self.lock.read_text(), text)
                result = self.sync()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(summary + "sync: wrote stringline.lock.json", result.stdout)
                self.assertEqual(self.lock.read_text(), original)

    def test_the_pin_must_be_a_commit_of_a_repository(self):
        rev, url = self.rev, self.source.as_uri()
        cases = [
            ("acme/estate@main", "rev must be a full commit SHA"),
            (f"acme/estate@{rev[:12]}", "rev must be a full commit SHA"),
            (f"acme/estate@{rev.upper()}", "rev must be a full commit SHA"),
            ({"url": url, "rev": "v1.0.0"}, "rev must be a full commit SHA"),
            ("acme/estate", "estate must be <owner>/<repo>@<commit SHA>"),
            ({"repo": "acme/estate", "url": url, "rev": rev}, "estate must be"),
            ({"url": url, "rev": rev, "ref": "main"}, "estate must be"),
            (f"acme/..@{rev}", "repo must be a GitHub <owner>/<repo>"),
            ({"url": "git://example.invalid/estate", "rev": rev}, "url must start with https://, ssh:// or file://"),
            ({"url": "ext::sh -c true", "rev": rev}, "url must start with"),
            ({"url": url, "rev": rev, "path": "../up"}, "path must be a relative directory"),
            ({"url": url, "rev": rev, "path": "/abs"}, "path must be a relative directory"),
        ]
        for estate, message in cases:
            for command in ("sync", "index"):
                with self.subTest(estate=estate, command=command):
                    self.link(estate=estate)
                    self.assertFails(self.run_cli(command), "SL-MAN-006", message)
        for extra, code in (({"component": "api:commerce/checkout"}, "SL-MAN-008"),
                            ({"external": {"platform": f"acme/platform@{rev}"}}, "SL-MAN-005")):
            with self.subTest(extra):
                self.link(rev, **extra)
                self.assertFails(self.sync(), code, "stringline.yaml")
        # org and estate fail as one problem, whichever command reads them.
        self.link(rev, org="acme")
        for command in ("sync", "index", "check"):
            with self.subTest(command):
                self.assertFails(self.run_cli(command), "SL-MAN-007", "set org in an estate or estate in a linked "
                                 "repository, not both")
        self.assertFalse(self.lock.exists())
        # A repeated key at any depth is no pin, nor are two spellings of one key.
        for text, marker, rule in ((f'estate: {{url: {url}, url: {url}, rev: "{rev}"}}\n', "url:", "duplicate key"),
                                   (f'estate: {{url: {url}, rev: "{rev}"}}\nverify: [{{yes: 0, true: 1}}]\n', "true:",
                                    "one key spelled two ways")):
            with self.subTest(rule):
                text = f'stringline: "{PIN}"\n{text}'
                (self.app / "stringline.yaml").write_text(text)
                self.assertFails(self.sync(), "SL-MAN-001", f"invalid YAML at {place(text, marker)}: {rule}\n")

    def test_a_lock_that_does_not_match_fails_with_run_sync(self):
        self.sync()
        original = self.lock.read_text()
        lock = json.loads(original)
        entry = lock["external"]["estate"]

        def edited(**changes):
            return dumps({**lock, "external": {"estate": entry | changes}})

        url = "https://user:hunter2@example.invalid/estate"
        cases = [
            (dumps(lock | {"format": 4}), "SL-LOCK-002", "has a format this release does not read (format 3)"),
            (dumps(lock | {"format": True}), "SL-LOCK-002", "has a format this release does not read (format 3)"),
            # An earlier release wrote format 1, where a column without a label read as none: sync rewrites it.
            (dumps(lock | {"format": 1}), "SL-LOCK-002",
             "was written in format 1 by an earlier release; sync rewrites it in format 3; run `stringline sync`"),
            (original.replace(f'"rev": "{self.rev}"', f'"rev": "{self.rev}",\n      "rev": "{self.rev}"'),
             "SL-LOCK-003", "has a key twice in one object"),
            (original.replace('"name": "currency",', '"name": "currency",\n "name": "currency",'),
             "SL-LOCK-003", "has a key twice in one object"),
            (f'{{"{url}": 1, "{url}": 2}}', "SL-LOCK-003", "has a key twice in one object"),
            (dumps(lock | {url: 1}), "SL-LOCK-001", "expected format and external, and nothing else"),
            (dumps({**lock, "external": {**lock["external"], url: []}}), "SL-LOCK-001",
             "external holds an entry under another alias than estate"),
            ("{", "SL-LOCK-001", "invalid JSON"),
            (original.replace('"required": true', '"required": NaN', 1), "SL-LOCK-001", "NaN is not JSON"),
            (original.replace('"required": true', '"required": 1e400', 1), "SL-LOCK-001", "1e400 is not a finite number"),
            (original.replace('"required": true', f'"required": {"9" * 4301}', 1), "SL-LOCK-001",
             "holds a number too long to read"),
            # The same limit on every Python release: json itself reads 1,100 levels on some and not on others, and
            # 200,000 on none.
            *((original.replace('"required": true', f'"required": {"[" * depth}0{"]" * depth}', 1), "SL-LOCK-001",
               "nests too deeply to read") for depth in (federation.DEPTH - 7, 1100, 200_000)),
            (edited(definitions=[]), "SL-LOCK-001", "external.estate is not an entry sync writes"),
            (dumps(lock | {"extra": 1}), "SL-LOCK-001", "expected format and external"),
            (edited(path="estate"), "SL-LOCK-004", "but stringline.yaml pins"),
            (edited(rev="0" * 40), "SL-LOCK-004", "but stringline.yaml pins"),
            (edited(url=(self.tmp / "other").as_uri()), "SL-LOCK-004", "holds estate from another source than "
             "stringline.yaml pins"),
            (dumps({**lock, "external": {**lock["external"], url: entry}}), "SL-LOCK-004",
             "holds an alias that stringline.yaml does not pin"),
            (dumps({**lock, "external": {}}), "SL-LOCK-004", "lacks estate, which stringline.yaml pins"),
        ]
        for text, code, message in cases:
            for command in (("index",), ("sync", "--check")):
                with self.subTest(message=message, command=command):
                    self.lock.write_text(text)
                    result = self.run_cli(*command)
                    self.assertFails(result, code, message)
                    self.assertIn("run `stringline sync`", result.stderr)
                    self.assertNotIn("hunter2", result.stdout + result.stderr)
        # Plain sync rebuilds a lock it cannot read.
        for value in ("-1e400", "9" * 4301, f'{"[" * 1100}0{"]" * 1100}'):
            with self.subTest(rebuilds=value[:8]):
                self.lock.write_text(original.replace('"required": true', f'"required": {value}', 1))
                self.assertEqual(self.sync().returncode, 0)
                self.assertEqual(self.lock.read_text(), original)
        # And one an earlier release wrote in format 1.
        self.lock.write_text(dumps(lock | {"format": 1}))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(self.lock.read_text(), original)
        self.lock.unlink()
        self.assertFails(self.run_cli("index"), "SL-LOCK-001", "no lock; run `stringline sync`")

    def state(self):
        """Everything sync may write, with each mode and content: the linked repository but stringline.yaml."""
        return {path: entry for path, entry in snapshot(self.app).items() if path != "stringline.yaml"}

    def assertKeeps(self, result, code, message):
        """A failed sync names why and leaves the lock, the schema files and no scratch file behind."""
        self.assertFails(result, code, message)
        self.assertEqual(self.state(), self.kept)

    def test_links_outside_paths_and_failing_estates_keep_the_lock(self):
        self.sync()
        self.kept = self.state()
        # A link anywhere in the estate, also one that points inside it.
        (self.source / "CLAUDE.md").symlink_to("AGENTS.md")
        self.link(commit(self.source, "link"))
        self.assertKeeps(self.sync(), "SL-SYNC-002", "CLAUDE.md is a symlink; sync follows no links")
        (self.source / "CLAUDE.md").unlink()
        # A fixture pair outside the estate, which the estate's own check would read.
        outside = self.tmp / "outside/pair"
        shutil.copytree(self.source / "sinks/fixtures/crm/order.basic", outside)
        sink = self.source / "sinks/crm.yaml"
        sink.write_text(sink.read_text().replace("fixtures: [sinks/fixtures/crm/order.basic]", f"fixtures: [{outside}]"))
        self.link(commit(self.source, "outside"))
        result = self.sync()
        self.assertKeeps(result, "SL-SYNC-003", "does not check clean, so it has no export: SL-SNK-022 in sinks/crm.yaml")
        self.assertNotIn(str(outside), result.stderr)
        # A sink that is off reads nothing outside the estate either: the refusal stays an error, for a fixture pair
        # and for a payload schema.
        reads_outside = sink.read_text()
        sink.write_text(reads_outside.replace("enabled: true", "enabled: false"))
        self.link(commit(self.source, "outside, off"))
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-SNK-022 in sinks/crm.yaml")
        sink.write_text(sink.read_text().replace(f"fixtures: [{outside}]", "fixtures: [sinks/fixtures/crm/order.basic]")
                        .replace("sinks/schemas/crm.order.schema.yaml", "../outside.schema.yaml"))
        self.link(commit(self.source, "outside schema, off"))
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-SNK-022 in sinks/crm.yaml")
        sink.write_text(reads_outside)
        # An estate that does not check clean at the pin has no export.
        sink.write_text(sink.read_text().replace(f"fixtures: [{outside}]", "fixtures: [sinks/fixtures/crm/order.basic]")
                        .replace("[currency, columns.currency]", "[currency_code, columns.currency]"))
        self.link(commit(self.source, "unknown column"))
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-SNK-014 in "
                         "sinks/crm.yaml\n")

    def test_a_sink_profile_sync_cannot_read_writes_no_lock(self):
        self.sync()
        self.kept = self.state()
        sinks = self.source / "sinks"
        (sinks / "a_crm.yaml").write_text((sinks / "crm.yaml").read_text().replace("sink: crm", "sink: a_crm")
                                          .replace("enabled: true", "enabled: false"))
        (sinks / "schemas/crm.order.schema.yaml").write_text("$ref: '#/$defs/missing'\n")
        self.link(commit(self.source, "shared unresolved payload schema"))
        reads, confined = [], federation.confined

        def failing_reader(estate, boundary):
            real = confined(estate, boundary)

            def read(path):
                if Path(path) == Path("sinks/crm.yaml"):
                    reads.append(path)
                    if len(reads) == 1:
                        raise OSError("EXAMPLE_ONLY")
                return real(path)

            return read

        # The first read of the enabled sink fails: sync reports it and writes nothing.
        with contextlib.chdir(self.app), mock.patch.object(federation, "confined", failing_reader):
            settings, problem = checker.read_manifest(checker.Estate(Path.cwd()).read)
            self.assertIsNone(problem)
            found, _ = federation.sync(Path.cwd(), settings)
        self.assertEqual([(d.code, d.severity) for d in found], [("SL-SYNC-003", "error")])
        self.assertIn("SL-READ-004 in sinks/crm.yaml", found[0].message)
        self.assertEqual(len(reads), 1)
        self.assertNotIn("EXAMPLE_ONLY", str(found))
        self.assertEqual(self.state(), self.kept)

    def test_a_label_the_estate_must_fix_says_how(self):
        self.sync()
        self.kept = self.state()
        # A label an earlier estate wrote as a structure: the estate fixes it, the repository pins that commit and syncs.
        self.edit("contracts/commerce/orders.odcs.yaml", "value: indirect, vendor: acme}", "value: {kind: indirect}, vendor: acme}")
        self.link(commit(self.source, "structured label"))
        result = self.sync()
        self.assertKeeps(result, "SL-SYNC-003", "SL-CON-005 in contracts/commerce/orders.odcs.yaml; label it none, "
                         "indirect or direct in the estate, then pin that commit and sync\n")
        self.assertNotIn("kind", result.stderr)

    def test_a_crafted_tree_cannot_write_outside_the_estate(self):
        self.sync()
        self.kept = self.state()
        blob = git(self.source, "hash-object", "-w", "--stdin", data="planted\n")
        inner = git(self.source, "mktree", data=f"100644 blob {blob}\tplanted\n")
        # Git checks out neither name, but a tree may hold them.
        for name in ("..", ".git"):
            with self.subTest(name):
                root = git(self.source, "mktree", data=f"040000 tree {inner}\t{name}\n100644 blob {blob}\tstringline.yaml\n")
                crafted = git(self.source, "commit-tree", root, "-m", "crafted")
                git(self.source, "update-ref", f"refs/heads/crafted-{len(name)}", crafted)
                self.link(crafted)
                self.assertKeeps(self.sync(), "SL-SYNC-002", "(name not shown) is a path outside the estate")

    def test_an_unreachable_commit_or_denied_access_keeps_the_lock(self):
        self.sync()
        self.kept = self.state()
        other = self.tmp / "other"
        other.mkdir()
        (other / "README.md").write_text("elsewhere\n")
        self.link(commit(other, "elsewhere"))
        self.assertKeeps(self.sync(), "SL-SYNC-001", "unknown commit")
        self.link(self.rev)
        if os.geteuid() == 0:
            self.skipTest("root reads any directory")
        self.source.chmod(0)
        self.addCleanup(self.source.chmod, 0o755)
        self.assertKeeps(self.sync(), "SL-SYNC-001", "cannot fetch")
        self.assertKeeps(self.sync("--check"), "SL-SYNC-001", "no repository there, or no access")

    def test_no_credential_in_a_pin_the_lock_or_git_output_is_printed_or_locked(self):
        secret = "EXAMPLE_ONLY_s3cret"
        host = "example.invalid/acme/estate.git"
        urls = [f"https://user:{secret}@{host}", f"https://{secret}@{host}", f"file://{secret}@{self.source}",
                f"ssh://git:{secret}@{host}", f"https://{host}?access_token={secret}", f"https://{host}#{secret}",
                f"https://{host} {secret}", f"https://{host}\n{secret}",
                # Git reads https:/// as https://, and decodes %3A and %40 in a user name.
                f"https:///user:{secret}@127.0.0.1:1/estate.git", f"ssh://git%3A{secret}@[::1]:22/estate.git",
                f"ssh://git%40{secret}@{host}"]
        # A path is read as written, before https:// folds into a directory name.
        paths = [{"url": self.source.as_uri(), "rev": self.rev, "path": path}
                 for path in (f"https://user:{secret}@{host}", f"user:{secret}@{host}", f"estate/{secret}%40x")]
        for estate in [{"url": url, "rev": self.rev} for url in urls] + paths + [
                f"https://x-access-token:{secret}@{host}@{self.rev}"]:
            for command in (("sync",), ("index",), ("check",), ("check", "--json")):
                with self.subTest(estate=estate, command=command):
                    self.link(estate=estate)
                    result = self.run_cli(*command)
                    self.assertNotIn(secret, result.stdout + result.stderr)
                    self.assertIn("SL-MAN-006", result.stdout + result.stderr)
        self.assertFalse(self.lock.exists())
        # ssh:// names its user, as GitHub's git@ does, and a host may be an IPv6 address.
        for url in (f"ssh://git@{host}", "ssh://git@[::1]:22/estate.git", "https://[::1]/estate.git"):
            pin = {"url": url, "rev": self.rev}
            self.assertEqual(federation.pinned({"estate": pin}), pin | {"path": "."})
        # A lock that names a credential, by hand, is no lock sync writes.
        self.link(self.rev)
        self.assertEqual(self.sync().returncode, 0)
        lock = json.loads(self.lock.read_text())
        for source in ({"url": urls[0]}, {"url": urls[-3]}, {"url": urls[-2]},
                       {"repo": f"https://x-access-token:{secret}@github.com/acme/estate"}):
            entry = {key: value for key, value in lock["external"]["estate"].items() if key not in ("repo", "url")}
            self.lock.write_text(dumps({"format": 3, "external": {"estate": entry | source}}))
            for command in (("index",), ("sync", "--check"), ("check",)):
                with self.subTest(source=source, command=command):
                    result = self.run_cli(*command)
                    self.assertNotIn(secret, result.stdout + result.stderr)
                    self.assertNotEqual(result.returncode, 0)
            self.assertIn("external.estate is not an entry sync writes", self.run_cli("index").stderr)
        # Git repeats a URL insteadOf configures, token and all, also in a query: sync prints nothing Git wrote.
        self.link(estate=f"acme/estate@{self.rev}")
        for key, reason in ((f"url.https://x-access-token:{secret}\n@github.com/.insteadOf", "invalid Git configuration"),
                            (f"url.https://127.0.0.1:1/mirror?access_token={secret}&path=.insteadOf",
                             "cannot reach the host")):
            with self.subTest(reason):
                env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "https://github.com/"}
                result = self.sync(env=env)
                self.assertFails(result, "SL-SYNC-001", f"estate: cannot fetch acme/estate@{self.rev[:12]} from "
                                 f"https://github.com/acme/estate.git: {reason}\n")
                self.assertNotIn(secret, result.stdout + result.stderr)
        # Nor do check and index, in an estate or in a checkout that sets both org and estate.
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.https://x-access-token:{secret}\n@github.com/.insteadOf",
               "GIT_CONFIG_VALUE_0": "https://github.com/"}
        manifest = self.source / "stringline.yaml"
        for both in (False, True):
            if both:
                manifest.write_text(manifest.read_text() + f"estate: acme/estate@{self.rev}\n")
            for command in (("check",), ("check", "--json"), ("index",)):
                with self.subTest(both=both, command=command):
                    result = cli(*command, "--root", str(self.source), cwd=self.tmp, env=env)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    if both:
                        # A manifest that cannot be read fails before Git runs.
                        self.assertIn("SL-MAN-007", result.stdout + result.stderr)
                        self.assertNotIn("SL-GIT-003", result.stdout + result.stderr)
                    else:
                        self.assertIn("SL-GIT-003", result.stdout + result.stderr)
                        self.assertIn("cannot read Git history: ", result.stdout + result.stderr)
                        self.assertIn("invalid Git configuration", result.stdout + result.stderr)
                    self.assertNotIn(secret, result.stdout + result.stderr)
        # --from takes a local path and prints nothing typed after it.
        self.link(self.rev)
        self.assertEqual(self.sync().returncode, 0)
        kept = self.lock.read_text()
        for value, message in ((f"estate=https://user:{secret}@site.invalid/test", "estate must be a local path, not a URL"),
                               (f"estate=git:{secret}@{host}", "estate must be a local path"),
                               (f"estate={secret}@example.invalid:acme/estate.git", "estate must be a local path"),
                               (f"https://user:{secret}@site.invalid/test", "expected ALIAS=CLONE"),
                               (f"https://user:{secret}@site.invalid/test=../estate", "expected ALIAS=CLONE")):
            for check in ((), ("--check",)):
                with self.subTest(value=value, check=check):
                    result = self.sync(*check, "--from", value)
                    self.assertFails(result, "SL-CLI-001", message, 2)
                    self.assertNotIn(secret, result.stdout + result.stderr)
                    self.assertEqual(self.lock.read_text(), kept)

    def test_the_sha_of_an_annotated_tag_is_no_pin(self):
        self.sync()
        self.kept = self.state()
        git(self.source, "tag", "-a", "v1", "-m", "fixture")
        tag = git(self.source, "rev-parse", "v1")
        self.assertNotEqual(tag, self.rev)
        self.link(tag)
        self.assertKeeps(self.sync(), "SL-SYNC-001", f"estate@{tag[:12]} names a tag, not a commit")

    def test_only_https_ssh_and_file_are_fetched(self):
        # The short form names a GitHub repository, which url.<base>.insteadOf may point elsewhere.
        mirror = self.tmp / "github/acme/estate.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.source), str(mirror)], check=True, capture_output=True)
        self.link(estate=f"acme/estate@{self.rev}")
        for base, result in (((self.tmp / "github").as_uri() + "/", 0), ("git://example.invalid/", 1)):
            with self.subTest(base):
                env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{base}.insteadOf",
                       "GIT_CONFIG_VALUE_0": "https://github.com/"}
                outcome = self.sync(env=env)
                self.assertEqual(outcome.returncode, result, outcome.stderr)
        self.assertIn("Git may fetch over https, ssh or file only", outcome.stderr)
        entry = json.loads(self.lock.read_text())["external"]["estate"]
        self.assertEqual((entry["repo"], entry["rev"], entry["path"]), ("acme/estate", self.rev, "."))
        self.assertNotIn("url", entry)

    def test_from_reads_the_commit_not_the_working_tree(self):
        self.sync()
        expected = self.lock.read_bytes()
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.source), str(clone)], check=True, capture_output=True)
        # A dirty tree: a changed contract, a staged sink and an untracked file; the remote is gone.
        contract = clone / "contracts/commerce/orders.odcs.yaml"
        contract.write_text(contract.read_text().replace("name: currency", "name: currency_code"))
        (clone / "sinks/crm.yaml").write_text("sink: crm\nenabled: maybe\n")
        git(clone, "add", "sinks/crm.yaml")
        (clone / "contracts/commerce/extra.odcs.yaml").write_text("not: a contract\n")
        self.source.rename(self.tmp / "gone")
        self.lock.unlink()
        self.assertFails(self.sync(), "SL-SYNC-001", "cannot fetch")
        result = self.sync("--from", f"estate={clone}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lock.read_bytes(), expected)
        # A relative clone is relative to where stringline runs.
        result = self.sync("--check", "--from", "estate=clone")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFails(self.sync("--from", f"platform={clone}"), "SL-CLI-001", "--from names platform")
        self.assertFails(self.sync("--from", "estate"), "SL-CLI-001", "expected ALIAS=CLONE", 2)

    def test_an_estate_in_a_subdirectory(self):
        mono = self.tmp / "mono"
        shutil.copytree(EXAMPLE, mono / "estate")
        (mono / "CODEOWNERS").write_text("* @acme/commerce\n")
        (mono / "src").mkdir()
        (mono / "src/app.py").write_text("print('app')\n")
        # Links outside the estate directory are never read.
        (mono / "README.md").symlink_to("src/app.py")
        rev = commit(mono)
        self.link(estate={"url": mono.as_uri(), "rev": rev, "path": "estate/"})
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"sync: estate: estate@{rev[:12]} (estate), definitions: 2", result.stdout)
        entry = json.loads(self.lock.read_text())["external"]["estate"]
        self.assertEqual((entry["path"], entry["definitions"]["dataset:commerce/orders"]["file"]),
                         ("estate", "contracts/commerce/orders.odcs.yaml"))
        self.assertEqual(self.offline("index").returncode, 0)
        self.assertEqual(self.offline("check").returncode, 0)
        self.kept = self.state()
        for path, code, message in (("src", "SL-SYNC-003", "has no export: SL-MAN-001 in stringline.yaml\n"),
                                    ("missing", "SL-SYNC-003", "has no directory missing"),
                                    ("README.md", "SL-SYNC-002", "README.md is a symlink")):
            with self.subTest(path):
                self.link(estate={"url": mono.as_uri(), "rev": rev, "path": path})
                self.assertKeeps(self.sync(), code, message)
        # The estate directory may not sit below a link either.
        (mono / "linked").symlink_to("estate")
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono, "link"), "path": "linked/sinks"})
        self.assertKeeps(self.sync(), "SL-SYNC-002", "linked is a symlink")

    def test_a_context_link_outside_a_nested_estate_does_not_block_sync(self):
        mono = self.tmp / "mono"
        estate = mono / "estate"
        shutil.copytree(EXAMPLE, estate)
        (mono / "CODEOWNERS").write_text("* @acme/commerce\n")
        policy = mono / "policy.md"
        policy.write_text("Returns\n")
        page = estate / "context/commerce/order.md"
        page.write_text(page.read_text() + "\nSee [returns](../../../policy.md).\n")
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono), "path": "estate/"})
        result = cli("check", "--root", str(estate), cwd=self.tmp)
        self.assertNotIn("SL-CTX-005", result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        for args in ((), ("--check",)):
            result = self.sync(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
        policy.unlink()
        result = cli("check", "--root", str(estate), cwd=self.tmp)
        self.assertIn("warning: SL-CTX-005", result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_subdirectory_estate_takes_the_repositorys_codeowners(self):
        mono = self.tmp / "mono"
        shutil.copytree(EXAMPLE, mono / "hubs/data")
        rules = (mono / "hubs/data/CODEOWNERS").read_text().replace("/", "/hubs/data/", 1).replace("\n/", "\n/hubs/data/")
        (mono / "hubs/data/CODEOWNERS").unlink()
        (mono / ".github").mkdir()
        (mono / ".github/CODEOWNERS").write_text("/src/ @acme/web\n/.github/CODEOWNERS @acme/commerce\n" + rules)
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono), "path": "hubs/data"})
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.kept = self.state()
        # The rules GitHub reads decide, a rule for a directory above the estate included.
        (mono / ".github/CODEOWNERS").write_text("/.github/CODEOWNERS @acme/commerce\n" + rules + "/hubs/ @acme/other\n")
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono, "other"), "path": "hubs/data"})
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-OWN-002 in "
                         "org/catalog-info.yaml")
        (mono / ".github/CODEOWNERS").write_text("* @acme/commerce\n/hubs/** @acme/other\n")
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono, "ancestor wildcard"), "path": "hubs/data"})
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-OWN-001")
        # The owner file is read for ownership alone: a declaration may not read it, nor another one sync extracted.
        (mono / ".github/CODEOWNERS").write_text("* @acme/commerce\n")
        (mono / "docs").mkdir()
        (mono / "docs/CODEOWNERS").write_text("true\n")
        sink = mono / "hubs/data/sinks/segment_spec.yaml"
        sink.write_text(sink.read_text().replace("sinks/schemas/segment_spec.order_completed.schema.yaml",
                                                 "../../docs/CODEOWNERS"))
        self.link(estate={"url": mono.as_uri(), "rev": commit(mono, "owner file as schema"), "path": "hubs/data"})
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-SNK-022 in sinks/segment_spec.yaml")

    def test_a_schema_that_inlines_a_hidden_shared_file_locks_nothing(self):
        self.assertEqual(self.sync().returncode, 0)
        self.kept = self.state()
        (self.source / "events/_shared").mkdir()
        (self.source / "events/_shared/.ids.schema.yaml").write_text("$defs:\n  order_id: {type: string, minLength: -1}\n")
        self.edit("events/commerce/order.placed.v1.schema.yaml", "../_shared.schema.yaml#/$defs/order_id",
                  "../_shared/.ids.schema.yaml#/$defs/order_id")
        self.link(commit(self.source, "hidden shared schema"))
        self.assertKeeps(self.sync(), "SL-SYNC-003", "SL-EVT-012 in events/commerce/order.placed.v1.schema.yaml")

    def test_component_must_be_one_the_estate_defines(self):
        self.link(self.rev, component="component:commerce/checkout")
        self.assertEqual(self.sync().returncode, 0)
        self.kept = self.state()
        self.assertEqual(self.run_cli("index").returncode, 0)
        self.link(self.rev, component="component:commerce/gone")
        message = "stringline.yaml:component: component component:commerce/gone is not defined by the estate at"
        self.assertKeeps(self.sync(), "SL-LINK-002", message)
        self.assertFails(self.sync("--check"), "SL-LINK-002", message)
        # Offline, the lock no longer holds what stringline.yaml names.
        for command, status in (("index", 1), ("check", 2)):
            with self.subTest(command):
                result = self.offline(command)
                self.assertFails(result, "SL-LOCK-005", "lacks component:commerce/gone, which stringline.yaml names; "
                                 "run `stringline sync`", status)
                self.assertIn("holds component:commerce/checkout, which stringline.yaml does not name", result.stderr)

    def test_an_estate_of_another_release_is_recorded(self):
        manifest = self.source / "stringline.yaml"
        manifest.write_text(manifest.read_text().replace(f'stringline: "{PIN}"', 'stringline: "0.9"'))
        self.link(commit(self.source, "0.9"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(json.loads(self.lock.read_text())["external"]["estate"]["stringline"], "0.9")
        for result in (self.sync("--check"), self.offline("check"), self.offline("index")):
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_and_index_read_stringline_yaml_once(self):
        self.sync()
        for root, codes in ((self.source, (0, 0)), (self.app, (0, 0))):
            for command, code in zip(("check", "index"), codes):
                with self.subTest(root=root.name, command=command), \
                        mock.patch.object(checker, "manifest", wraps=checker.manifest) as manifest, \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(run([command, "--root", str(root)]), code)
                    self.assertEqual(manifest.call_count, 1)

    # PR 3: uses, a lock scoped to it, the schema files and check in a linked repository.

    def test_the_lock_holds_only_what_uses_names(self):
        # A second major and a second dataset that nothing uses.
        self.major(2)
        refunds = (self.source / "contracts/commerce/orders.odcs.yaml").read_text()
        (self.source / "contracts/commerce/refunds.odcs.yaml").write_text(
            refunds.replace("orders", "refunds").replace("net_minor", "refund_secret_minor"))
        self.link(commit(self.source, "unused"), component="component:commerce/checkout")
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = json.loads(self.lock.read_text())["external"]["estate"]
        self.assertEqual(sorted(entry["definitions"]), ["component:commerce/checkout", "dataset:commerce/orders", self.EVENT])
        self.assertEqual(list(entry["definitions"][self.EVENT]["majors"]), ["1"])
        self.assertEqual([(row["sink"], row["dataset"]) for row in entry["sinks"]], [("crm", "dataset:commerce/orders")])
        self.assertNotIn("refund", self.lock.read_text())
        self.assertEqual(sorted(str(path.relative_to(self.app)) for path in (self.app / "stringline").rglob("*")
                                if path.is_file()), ["stringline/contracts/commerce/orders.odcs.yaml", self.V1])
        kept = self.state()
        for result in (self.sync(), self.sync("--check"), self.offline("check")):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.state(), kept)
        # Equality ignores the order of uses and their columns: neither needs a sync.
        self.uses = [self.USES[1], {"dataset": "dataset:commerce/orders", "columns": ["order_id", "placed_at"]}]
        self.link(self.pinned, component="component:commerce/checkout")
        for result in (self.offline("check"), self.offline("index"), self.sync("--check")):
            self.assertEqual(result.returncode, 0, result.stderr)
        # It holds in both directions.
        for uses, component, message in (
                (self.USES + [{"event": self.EVENT, "major": 2}], "component:commerce/checkout",
                 f"lacks {self.EVENT} v2, which stringline.yaml uses"),
                (self.USES + [{"dataset": "dataset:commerce/refunds"}], "component:commerce/checkout",
                 "lacks dataset:commerce/refunds, which stringline.yaml names"),
                (self.USES[:1], "component:commerce/checkout", f"holds {self.EVENT}, which stringline.yaml does not name"),
                (self.USES, None, "holds component:commerce/checkout, which stringline.yaml does not name")):
            with self.subTest(message):
                self.uses = uses
                self.link(self.pinned, component=component)
                self.assertFails(self.offline("check"), "SL-LOCK-005", f"{message}; run `stringline sync`", 2)
                self.assertFails(self.offline("index"), "SL-LOCK-005", message)
                self.assertEqual(self.state(), kept)

    def test_uses_lists_distinct_event_majors_and_datasets(self):
        self.sync()
        orders = "dataset:commerce/orders"
        cases = [
            (None, "SL-LINK-001", "stringline.yaml: lists nothing under uses, so check has nothing to check"),
            ([], "SL-MAN-009", "stringline.yaml:uses: uses must be a non-empty list"),
            ([{"event": self.EVENT, "major": 1, "dataset": orders}], "SL-MAN-009", "uses[0]: expected event and major"),
            ([{"columns": ["order_id"]}], "SL-MAN-009", "uses[0]: expected event and major"),
            ([{"event": orders, "major": 1}], "SL-MAN-009", "uses[0]: event must be an event ID"),
            ([{"dataset": self.EVENT}], "SL-MAN-009", "uses[0]: dataset must be a dataset ID"),
            ([{"event": self.EVENT}], "SL-MAN-009", "uses[0]: expected event and major"),
            ([{"event": self.EVENT, "major": True}], "SL-MAN-009", "uses[0]: major must be a positive integer"),
            ([{"event": self.EVENT, "major": 0}], "SL-MAN-009", "uses[0]: major must be a positive integer"),
            ([{"dataset": orders, "role": "consumer"}], "SL-MAN-009", "uses[0]: expected event and major"),
            ([{"event": self.EVENT, "major": 1}, {"event": self.EVENT, "major": 1}], "SL-MAN-009",
             f"uses[1]: repeats {self.EVENT} v1"),
            ([{"dataset": orders, "columns": ["order_id"]}, {"dataset": orders, "columns": ["currency"]}], "SL-MAN-009",
             f"uses[1]: lists {orders} twice"),
            ([{"dataset": orders, "columns": []}], "SL-MAN-009", "uses[0]: columns must be a non-empty list"),
            ([{"dataset": orders, "columns": ["order_id", "order_id"]}], "SL-MAN-009", "uses[0]: columns must be"),
            ([{"dataset": orders, "columns": [""]}], "SL-MAN-009", "uses[0]: columns must be"),
        ]
        for uses, code, message in cases:
            with self.subTest(uses=uses):
                self.link(self.rev, uses=uses)
                self.assertFails(self.offline("check"), code, message, 2)
                if code == "SL-MAN-009":
                    self.assertFails(self.offline("index"), code, message)
                    self.assertFails(self.sync(), code, message)
        # Without uses, sync and index work on the pin and component alone.
        self.link(self.rev, uses=None)
        self.assertEqual(self.sync().returncode, 0)
        self.assertEqual(json.loads(self.offline("index").stdout)["definitions"], {})
        # A manifest that cannot be read leaves the mode unknown: 1, as in an estate, no sync hint and no Git.
        for text, message in (("uses: [\n", "invalid YAML"), ("uses: []\nuses: []\n",
                                                               "invalid YAML at line 4, column 1: duplicate key")):
            with self.subTest(message):
                (self.app / "stringline.yaml").write_text(f'stringline: "{PIN}"\nestate: acme/estate@{self.rev}\n{text}')
                for args in (("check",), ("check", "--json"), ("index",), ("check", "--base", "origin/main")):
                    result = self.offline(*args)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("SL-MAN-001", result.stdout + result.stderr)
                    self.assertIn(message, result.stdout + result.stderr)
                    self.assertNotIn("stringline sync", result.stdout + result.stderr)

    def test_a_schema_file_is_the_resolved_schema_cleaned(self):
        # A property named examples, examples at schema positions, and an examples key in literal data.
        self.edit("events/commerce/order.placed.v1.schema.yaml", "additionalProperties: true\n",
                  "additionalProperties: true\nexamples: [{order_id: o}]\n")
        self.edit("events/commerce/order.placed.v1.schema.yaml", "  placed_at: {type: string, format: date-time}\n",
                  "  placed_at: {type: string, format: date-time, examples: ['2026-01-01T00:00:00Z']}\n"
                  "  examples: {type: string, examples: [one]}\n"
                  "  flags: {const: {examples: [1]}, x-note: kept}\n")
        self.link(commit(self.source, "examples"))
        self.assertEqual(self.sync().returncode, 0)
        data = (self.app / self.V1).read_bytes()
        schema = json.loads(data)
        self.assertEqual(data, dumps(schema).encode())
        self.assertTrue(data.endswith(b"}\n"))
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         json.loads(self.lock.read_text())["external"]["estate"]["definitions"][self.EVENT]["majors"]["1"]["sha256"])
        self.assertNotIn(b'"$ref"', data)
        self.assertEqual(sorted(schema.keys() & {"x-event", "examples"}), [])
        self.assertEqual(schema["properties"]["examples"], {"type": "string"})
        self.assertNotIn("examples", schema["properties"]["placed_at"])
        self.assertEqual(schema["properties"]["flags"], {"const": {"examples": [1]}, "x-note": "kept"})
        self.assertEqual(schema["properties"]["currency"], {"type": "string", "pattern": "^[A-Z]{3}$"})
        self.assertEqual(schema["properties"]["customer_id"]["x-personal-data"], "indirect")
        # The estate's own fixtures validate against the file.
        fixtures = self.source / "events/fixtures/commerce/order.placed.v1"
        validator = Draft202012Validator(schema)
        validator.validate(json.loads((fixtures / "basic.json").read_text()))
        validator.validate(json.loads((fixtures / "placed.cloudevent.json").read_text())["data"])
        # A used schema with no JSON form, or of another dialect, fails before any write; an unused one does not.
        self.major(2, lambda text: text.replace("format: date-time, examples", "format: date-time, default: !!timestamp 2026-01-01, examples"))
        self.link(commit(self.source, "unused date"))
        self.assertEqual(self.sync().returncode, 0)
        self.kept = self.state()
        for old, new, message in (("format: date-time, examples", "format: date-time, default: !!timestamp 2026-01-01, examples",
                                   "has no JSON form\n"),
                                  ("https://json-schema.org/draft/2020-12/schema", "http://json-schema.org/draft-07/schema#",
                                   "declares a $schema other than https://json-schema.org/draft/2020-12/schema")):
            with self.subTest(message):
                self.edit("events/commerce/order.placed.v1.schema.yaml", old, new)
                self.link(commit(self.source, message))
                self.assertKeeps(self.sync(), "SL-SYNC-005", f"stringline.yaml:uses[1]: {self.EVENT} v1: "
                                 f"events/commerce/order.placed.v1.schema.yaml {message}")
                self.edit("events/commerce/order.placed.v1.schema.yaml", new, old)

    def test_check_and_sync_check_catch_a_damaged_file_and_sync_repairs_it(self):
        self.sync()
        original = self.state()
        v1 = self.app / self.V1
        damages = {
            "edited": lambda: v1.write_bytes(v1.read_bytes().replace(b'"type": "object"', b'"type": "array"')),
            "missing": v1.unlink,
            "CRLF": lambda: v1.write_bytes(v1.read_bytes().replace(b"\n", b"\r\n")),
            "stray": lambda: (self.app / "stringline/events/commerce/order.placed.v2.schema.json").write_text("{}\n"),
            "hidden": lambda: (self.app / "stringline/events/.cache/x").parent.mkdir() or
            (self.app / "stringline/events/.cache/x").write_text("x\n"),
        }
        messages = {"edited": "differs from its sha256", "missing": "is missing", "CRLF": "differs from its sha256",
                    "stray": "is not in stringline.lock.json; run `stringline sync`, which removes it",
                    "hidden": "is not in stringline.lock.json"}
        for name, damage in damages.items():
            with self.subTest(name):
                damage()
                damaged = self.state()
                self.assertFails(self.offline("check"), "SL-LOCK-006", messages[name], 2)
                self.assertFails(self.sync("--check"), "SL-SYNC-004", "run `stringline sync`")
                self.assertEqual(self.state(), damaged)
                result = self.sync()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("stringline.lock.json", result.stdout.split("unchanged", 1)[1])
                self.assertEqual({path: entry for path, entry in self.state().items() if path != "stringline/events/.cache"},
                                 original)
                self.assertEqual(self.offline("check").returncode, 0)

    def test_a_link_or_special_file_where_sync_writes_is_refused_before_any_write(self):
        self.sync()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        for name in ("stringline.lock.json", "stringline", "stringline/events/commerce", self.V1):
            for dangling in (False, True):
                with self.subTest(name=name, dangling=dangling):
                    path, moved = self.app / name, elsewhere / Path(name).name
                    path.rename(moved)
                    path.symlink_to(elsewhere / "gone" if dangling else moved)
                    self.kept, outside = self.state(), snapshot(elsewhere)
                    for args, status in ((("check",), 2), (("sync", "--check"), 1), (("sync",), 1)):
                        self.assertFails(self.offline(*args) if args == ("check",) else self.run_cli(*args),
                                         "SL-LOCK-007", f"{name}: is a symlink, which sync does not follow", status)
                    self.assertEqual((self.state(), snapshot(elsewhere)), (self.kept, outside))
                    path.unlink()
                    moved.rename(path)
        # A link at stringline/, stringline/events/ or a namespace directory is reported alone: nothing below it is
        # read, neither an unreadable directory, a FIFO nor a dangling link there.
        outside = self.tmp / "outside"
        for directory in (outside, outside / "events"):
            (directory / "commerce").mkdir(parents=True)
            os.mkfifo(directory / "commerce/order.placed.v1.schema.json")
            os.mkfifo(directory / "pipe")
            (directory / "outside-proof").symlink_to(self.tmp / "gone")
            (directory / "secret").mkdir()
            (directory / "secret").chmod(0)
            self.addCleanup((directory / "secret").chmod, 0o755)
        for name, target in (("stringline", outside), ("stringline/events", outside),
                             ("stringline/events/commerce", outside / "commerce")):
            with self.subTest(name=name, target=target.name):
                path, aside = self.app / name, self.tmp / "aside"
                path.rename(aside)
                path.symlink_to(target)
                kept = (self.lock.read_bytes(), snapshot(aside))
                for args, status in ((("check",), 2), (("sync", "--check"), 1), (("sync",), 1)):
                    result = self.offline(*args) if args == ("check",) else self.run_cli(*args)
                    self.assertEqual((result.returncode, result.stderr),
                                     (status, f"SL-LOCK-007 {name}: is a symlink, which sync does not follow; remove it "
                                              "and run `stringline sync`\n"))
                self.assertEqual((self.lock.read_bytes(), snapshot(aside)), kept)
                path.unlink()
                aside.rename(path)
        # A directory below stringline/events/ that cannot be listed stops sync and check, which say so.
        if os.geteuid() != 0:
            locked = self.app / "stringline/events/locked"
            locked.mkdir()
            locked.chmod(0)
            self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
            self.kept = self.state()
            for args, status in ((("check",), 2), (("sync", "--check"), 1), (("sync",), 1)):
                with self.subTest(args):
                    self.assertFails(self.offline(*args) if args == ("check",) else self.run_cli(*args), "SL-LOCK-007",
                                     "stringline/events/locked: cannot be listed", status)
            self.assertEqual(self.state(), self.kept)
            locked.chmod(0o755)
            locked.rmdir()
        # A FIFO at the lock is never opened, by any command.
        self.lock.rename(self.tmp / "lock")
        os.mkfifo(self.lock)
        for args, status in ((("check",), 2), (("index",), 1), (("sync", "--check"), 1), (("sync",), 1)):
            with self.subTest(args):
                result = subprocess.run([sys.executable, "-m", "stringline.cli", *args, "--root", str(self.app)],
                                        cwd=self.tmp, capture_output=True, text=True, timeout=60)
                self.assertFails(result, "SL-LOCK-007", "stringline.lock.json: is not a regular file", status)
        self.lock.unlink()
        (self.tmp / "lock").rename(self.lock)
        # A FIFO where a schema file goes, or a file where a directory goes.
        (self.app / self.V1).unlink()
        os.mkfifo(self.app / self.V1)
        self.kept = self.state()
        self.assertKeeps(self.sync(), "SL-LOCK-007", f"{self.V1}: is not a regular file")
        self.assertFails(self.offline("check"), "SL-LOCK-007", "is not a regular file", 2)
        shutil.rmtree(self.app / "stringline")
        (self.app / "stringline").write_text("not a directory\n")
        self.kept = self.state()
        self.assertKeeps(self.sync(), "SL-LOCK-007", "stringline: is not a directory")

    def test_a_name_that_differs_only_in_case_is_refused_before_any_write(self):
        self.assertEqual(self.sync().returncode, 0)
        # On a case-insensitive file system both spellings open the same file, so sync, comparing exact paths, would
        # count the renamed one an extra and delete the schema. Elsewhere the rename is a plain one, refused alike.
        insensitive = (self.app / self.V1.upper()).exists()
        for old, new in (("stringline/events/commerce", "stringline/events/COMMERCE"),
                         (self.V1, self.V1.replace("order.placed", "Order.placed")),
                         ("stringline/events", "stringline/Events"),
                         ("stringline/contracts", "stringline/Contracts"),
                         ("stringline.lock.json", "Stringline.lock.json")):
            with self.subTest(new=new, insensitive=insensitive):
                (self.app / old).rename(self.app / new)
                self.assertEqual((self.app / old).exists(), insensitive)
                self.kept = self.state()
                message = f"{new}: differs only in case from {old}, which sync writes; rename it to {Path(old).name}"
                for args in ((), ("--check",)):
                    self.assertKeeps(self.sync(*args), "SL-LOCK-008", message)
                self.assertFails(self.offline("check"), "SL-LOCK-008", message, 2)
                (self.app / new).rename(self.app / old)
                self.assertEqual(self.offline("check").returncode, 0)
        self.assertEqual(self.sync("--check").returncode, 0)

    def test_a_schema_file_that_cannot_be_read_is_structural_and_sync_replaces_it(self):
        if os.geteuid() == 0:
            self.skipTest("root reads any file")
        self.assertEqual(self.sync().returncode, 0)
        schema = self.app / self.V1
        schema.chmod(0)
        self.addCleanup(schema.chmod, 0o644)
        self.assertFails(self.offline("check"), "SL-LOCK-006", f"{self.V1}: cannot be read", 2)
        self.assertFails(self.sync("--check"), "SL-SYNC-004", f"{self.V1}: cannot be read", 1)
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"sync: wrote {self.V1}", result.stdout)
        self.assertEqual(stat.S_IMODE(schema.stat().st_mode), 0o644)
        self.assertEqual(self.offline("check").returncode, 0)

    def test_sync_fetch_uses_git_from_the_linked_repository_relative_path(self):
        caller = self.tmp / "caller"
        caller.mkdir()
        bindir = self.app / "bin"
        bindir.mkdir()
        (bindir / "git").symlink_to(shutil.which("git"))
        result = cli("sync", "--root", "../app", cwd=caller, env={"PATH": "bin"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.lock.is_file())

    def test_sync_preserves_caller_cwd_while_reading_both_estates(self):
        caller = Path.cwd()
        observed = []
        parse_manifest = checker.manifest

        def observe(*args, **kwargs):
            observed.append(Path.cwd())
            return parse_manifest(*args, **kwargs)

        with mock.patch.object(checker, "manifest", observe), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(["sync", "--root", str(self.app)]), 0)
        self.assertEqual([*observed, Path.cwd()], [caller, caller, caller])

    def test_sync_resolves_again_only_the_used_majors(self):
        self.major(2)
        self.link(commit(self.source, "v2"))
        with mock.patch.object(federation, "resolved", wraps=federation.resolved) as read, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run(["sync", "--root", str(self.app)]), 0)
        self.assertEqual([str(call.args[0]) for call in read.call_args_list],
                         ["events/commerce/order.placed.v1.schema.yaml"])

    def test_an_interrupted_sync_leaves_a_state_check_rejects_and_a_rerun_repairs(self):
        self.major(2)
        self.uses = self.USES + [{"event": self.EVENT, "major": 2}]
        self.link(commit(self.source, "v2"))
        self.assertEqual(self.sync().returncode, 0)
        for major in (1, 2):
            self.edit(f"events/commerce/order.placed.v{major}.schema.yaml", "description: A customer order",
                      "description: An order")
        self.link(commit(self.source, "descriptions"))
        written = []

        def failing(path, data):
            if written:
                raise OSError(28, "No space left on device")
            written.append(path)
            original(path, data)

        original = federation.replace
        with mock.patch.object(federation, "replace", failing), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
            status = run(["sync", "--root", str(self.app)])
        self.assertEqual((status, stderr.getvalue()), (1, "SL-LOCK-007 stringline/events/commerce/order.placed.v2.schema.json: "
                                                           "cannot be written: No space left on device; fix it and run "
                                                           "`stringline sync`\n"))
        self.assertEqual([path.name for path in written], ["order.placed.v1.schema.json"])
        self.assertEqual(self.offline("check").returncode, 2)
        self.assertEqual(self.sync().returncode, 0)
        result = self.offline("check")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sync_touches_nothing_outside_the_lock_and_managed_trees(self):
        self.sync()
        sentinels = {self.app / "sentinel.txt": b"keep\n", self.app / "stringline/README.md": b"keep too\n",
                     self.tmp / "outside.txt": b"outside\n"}
        for path, data in sentinels.items():
            path.write_bytes(data)
        # A forged lock names them as files, so it is no lock sync writes; sync reads no path from a lock.
        lock = json.loads(self.lock.read_text())
        majors = lock["external"]["estate"]["definitions"][self.EVENT]["majors"]
        majors["1"]["file"] = "../sentinel.txt"
        majors["2"] = majors["1"] | {"file": "../../outside.txt"}
        self.lock.write_text(dumps(lock))
        (self.app / "stringline/events/commerce/order.placed.v2.schema.json").write_text("{}\n")
        self.assertFails(self.offline("check"), "SL-LOCK-001", "external.estate is not an entry sync writes", 2)
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sync: removed stringline/events/commerce/order.placed.v2.schema.json", result.stdout)
        self.assertEqual({path: path.read_bytes() for path in sentinels}, sentinels)
        self.assertEqual(self.offline("check").returncode, 0)

    def test_sync_fails_on_a_missing_id_or_major_and_keeps_the_lock_and_files(self):
        self.major(2)
        self.uses = self.USES + [{"event": self.EVENT, "major": 2}]
        synced = commit(self.source, "v2")
        self.link(synced)
        self.assertEqual(self.sync().returncode, 0)
        self.kept = self.state()
        for uses, message in ((self.uses + [{"dataset": "dataset:commerce/gone"}], "uses[3]: dataset:commerce/gone"),
                              (self.uses + [{"event": self.EVENT, "major": 3}], f"uses[3]: {self.EVENT} v3"),
                              (self.uses + [{"event": "event:commerce/order.gone", "major": 1}],
                               "uses[3]: event:commerce/order.gone v1")):
            with self.subTest(message):
                self.link(self.pinned, uses=uses)
                self.assertKeeps(self.sync(), "SL-LINK-002", f"{message} is not defined by the estate at")
        # A used major removed upstream, its sibling kept.
        (self.source / "events/commerce/order.placed.v2.schema.yaml").unlink()
        self.link(commit(self.source, "v2 gone"))
        self.assertKeeps(self.sync(), "SL-LINK-002", f"uses[2]: {self.EVENT} v2 is not defined by the estate at")
        # Dropping one of two uses fails check until sync, which removes only that major's file.
        self.link(synced, uses=self.USES)
        v1 = (self.app / self.V1).stat().st_mtime_ns
        self.assertFails(self.offline("check"), "SL-LOCK-005", f"holds {self.EVENT} v2, which stringline.yaml does not use", 2)
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"  {self.EVENT}: major 2 removed\nsync: removed stringline/events/commerce/"
                      "order.placed.v2.schema.json\nsync: wrote stringline.lock.json\n", result.stdout)
        self.assertEqual((self.app / self.V1).stat().st_mtime_ns, v1)
        self.assertEqual(self.offline("check").returncode, 0)

    def test_the_summary_names_status_digest_and_major_changes(self):
        self.major(2)
        self.major(10)
        self.uses = [{"event": self.EVENT, "major": 1}, {"event": self.EVENT, "major": 2}]
        self.link(commit(self.source, "majors"))
        self.assertEqual(self.sync().returncode, 0)
        # A status-only edit leaves the schema file as it was.
        self.edit("events/commerce/order.placed.v1.schema.yaml", "  status: active", "  status: retired")
        self.link(commit(self.source, "retired"))
        v1 = (self.app / self.V1).read_bytes(), (self.app / self.V1).stat().st_mtime_ns
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"\n  {self.EVENT} v1: status active -> retired\nsync: wrote stringline.lock.json\n", result.stdout)
        self.assertEqual(((self.app / self.V1).read_bytes(), (self.app / self.V1).stat().st_mtime_ns), v1)
        self.assertFails(self.offline("check"), "SL-USE-002", f"uses[0]: {self.EVENT} v1 is retired at")
        # uses and the pin changed together, one major kept.
        self.edit("events/commerce/order.placed.v2.schema.yaml", "  status: active", "  status: retired")
        self.edit("events/commerce/order.placed.v2.schema.yaml", "description: A customer order", "description: An order")
        self.uses = [{"event": self.EVENT, "major": 10}, {"event": self.EVENT, "major": 2}]
        self.link(commit(self.source, "v2 retired"))
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"\n  {self.EVENT}: major 1 removed\n  {self.EVENT} v2: status active -> retired\n"
                      f"  {self.EVENT} v2: schema changed\n  {self.EVENT}: major 10 added\n", result.stdout)

    def test_the_summary_repeats_no_lock_value_that_is_not_a_plain_word(self):
        self.assertEqual(self.sync().returncode, 0)
        lock = json.loads(self.lock.read_text())
        entry = lock["external"]["estate"]
        orders, row = entry["definitions"]["dataset:commerce/orders"], entry["sinks"][0]
        url = "https://user:hunter2@example.invalid/estate"
        column = orders["columns"].pop("currency")
        forged = entry | {"definitions": entry["definitions"] | {"dataset:commerce/orders": orders | {
            "status": url, "columns": orders["columns"] | {url: column}}}, "sinks": [row | {"name": url}]}
        self.lock.write_text(dumps(lock | {"external": {"estate": forged}}))
        result = self.sync("--check")
        self.assertFails(result, "SL-SYNC-004", "differs from estate")
        self.assertNotIn("hunter2", result.stdout + result.stderr)
        for line in ("dataset:commerce/orders: status (not shown) -> active",
                     "dataset:commerce/orders: column currency added",
                     "dataset:commerce/orders: column (not shown) removed",
                     f"sink mapping {row['sink']}/{row['name']} (dataset:commerce/orders) added",
                     f"sink mapping {row['sink']}/(not shown) (dataset:commerce/orders) removed"):
            self.assertIn(f"\n  {line}\n", result.stdout)

    def test_an_address_prints_whole_or_not_at_all(self):
        contract = "contracts/commerce/orders.odcs.yaml"
        for old, new in (("project: acme-prod", 'project: "https://review:EXAMPLE_ONLY@example.invalid/test"'),
                         ("physicalName: orders", 'physicalName: "https://example.invalid/?token=head.EXAMPLE_ONLY.sig"')):
            with self.subTest(new):
                self.edit(contract, old, new)
                self.link(commit(self.source, new))
                self.assertEqual(self.sync().returncode, 0)
                # Both locks as sync wrote them: before, that address resolved to another dataset ID.
                lock = json.loads(self.lock.read_text())
                definitions = lock["external"]["estate"]["definitions"]
                orders = definitions["dataset:commerce/orders"]
                definitions["dataset:commerce/older"] = dict(orders)
                orders["address"] = []
                self.lock.write_text(dumps(lock))
                line = (f"\n  (address not shown) now resolves to dataset:commerce/orders (owner {orders['owner']}), "
                        f"was dataset:commerce/older (owner {orders['owner']})\n")
                for args, status in ((("--check",), 1), ((), 0)):
                    result = self.sync(*args)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn(line, result.stdout)
                    self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)
                self.edit(contract, new, old)
        for address, printed in (("bigquery:acme-prod.commerce.orders", "bigquery:acme-prod.commerce.orders"),
                                 ("bigquery:acme-prod.com merce.orders", "(address not shown)"),
                                 ("bigquery:acme-prod.commerce.head.PAYLOAD.SIGNATURE", "(address not shown)"),
                                 ("bigquery:acme.prod", "(address not shown)"), ("snowflake:a.b.c", "(address not shown)")):
            self.assertEqual(federation.shown(address, "address"), printed)

    def test_an_estate_finding_is_forwarded_by_its_code_and_file_alone(self):
        self.assertEqual(self.sync().returncode, 0)
        contract = self.source / "contracts/commerce/orders.odcs.yaml"
        self.edit("contracts/commerce/orders.odcs.yaml", "project: acme-prod",
                  'project: "https://review:EXAMPLE_ONLY@example.invalid/test"')
        # Two datasets declare one address: the estate's SL-CON-003 message names it.
        contract.with_name("older.odcs.yaml").write_text(contract.read_text().replace(
            "id: dataset:commerce/orders", "id: dataset:commerce/older").replace("name: orders\n", "name: older\n"))
        rev = commit(self.source, "one address, two datasets")
        self.link(rev)
        # A lock that holds the new pin, so sync --check reaches the estate check too.
        lock = json.loads(self.lock.read_text())
        lock["external"]["estate"]["rev"] = rev
        self.lock.write_text(dumps(lock))
        self.kept = self.state()
        for args in ((), ("--check",)):
            with self.subTest(args):
                result = self.sync(*args)
                self.assertKeeps(result, "SL-SYNC-003", "does not check clean, so it has no export: SL-CON-003 in "
                                 "contracts/commerce/")
                self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)

    def test_a_stray_file_is_named_only_by_the_file_grammar(self):
        self.assertEqual(self.sync().returncode, 0)
        events = self.app / "stringline/events"
        for name, printed in (("notes.json", "stringline/events/notes.json"), ("data:text,EXAMPLE_ONLY", "(name not shown)"),
                              (" notes.json", "(name not shown)"), ("notes.txt", "(name not shown)")):
            with self.subTest(name):
                (events / name).write_text("{}\n")
                check, sync_check = self.offline("check"), self.sync("--check")
                self.assertFails(check, "SL-LOCK-006", f"{printed}: is not in stringline.lock.json", 2)
                self.assertFails(sync_check, "SL-SYNC-004", f"{printed}: is not a file sync writes")
                result = self.sync()
                self.assertIn(f"sync: removed {printed}\n", result.stdout)
                self.assertFalse((events / name).exists())
                for each in (check, sync_check, result):
                    self.assertNotIn("EXAMPLE_ONLY", each.stdout + each.stderr)

    def test_a_value_outside_the_grammars_appears_in_no_output(self):
        secret = "EXAMPLE_ONLY"
        self.assertEqual(self.sync().returncode, 0)
        lock = json.loads(self.lock.read_text())

        def outputs():
            """Every output of the five commands that read what a linked repository holds; sync last, as it repairs."""
            commands = (("check",), ("check", "--json"), ("index",), ("sync", "--check"), ("sync",))
            results = [self.run_cli(*args) if args[0] == "sync" else self.offline(*args) for args in commands]
            return "".join(result.stdout + result.stderr for result in results)

        values = (f" data:text/plain,{secret}", f"orders\u0085{secret}.yaml", f"https://user:{secret}@example.invalid/x.yaml",
                  f"contracts/{secret}\x00.odcs.yaml")
        for value in values:
            for id_, key in (("dataset:commerce/orders", None), (self.EVENT, "1")):
                with self.subTest(value=value, id=id_):
                    forged = json.loads(dumps(lock))
                    fact = forged["external"]["estate"]["definitions"][id_]
                    (fact["majors"][key] if key else fact)["file"] = value
                    self.lock.write_text(dumps(forged))
                    self.assertNotIn(secret, outputs())
        # The estate directory a lock names, which fits stringline.yaml's grammar but not the one Stringline prints.
        forged = json.loads(dumps(lock))
        forged["external"]["estate"]["path"] = f"sub/.{secret}"
        self.lock.write_text(dumps(forged))
        self.assertNotIn(secret, outputs())
        for value in values[:3]:
            with self.subTest(stray=value):
                stray = self.app / "stringline/events" / value.replace("/", "_")
                stray.write_text("{}\n")
                text = outputs()
                self.assertNotIn(secret, text)
                self.assertIn("(name not shown)", text)
                self.assertFalse(stray.exists())
        # A used schema whose default has no JSON form, at a pin the lock holds, so sync --check reaches it too.
        schema, plain, url = "events/commerce/order.placed.v1.schema.yaml", "format: date-time}", \
            f"https://user:{secret}@example.invalid/x"
        for default in (f'!!set {{"{url}": null}}', f"!!binary {base64.b64encode(url.encode()).decode()}"):
            with self.subTest(default=default):
                self.edit(schema, plain, f"format: date-time, default: {default}}}")
                rev = commit(self.source, "no JSON form")
                self.link(rev)
                forged = json.loads(self.lock.read_text())
                forged["external"]["estate"]["rev"] = rev
                self.lock.write_text(dumps(forged))
                text = outputs()
                self.assertNotIn(secret, text)
                self.assertIn("has no JSON form", text)
                self.edit(schema, f"format: date-time, default: {default}}}", plain)
        self.link(commit(self.source, "a JSON form again"))
        self.assertEqual(self.sync().returncode, 0)
        # A stray sync cannot remove.
        if os.geteuid() != 0:
            events = self.app / "stringline/events"
            stray = events / f"data:text,{secret}"
            stray.write_text("{}\n")
            events.chmod(0o555)
            self.addCleanup(events.chmod, 0o755)
            text = outputs()
            self.assertNotIn(secret, text)
            self.assertIn("cannot be removed: Permission denied", text)
            events.chmod(0o755)
            stray.unlink()
        # A tagged manifest value.
        (self.app / "stringline.yaml").write_text(f'stringline: "{PIN}"\nestate: {{url: !!bool "{url}", rev: "{self.rev}"}}\n')
        text = outputs()
        self.assertNotIn(secret, text)
        self.assertIn("cannot read the value as !!bool", text)

    def test_a_link_put_in_place_while_sync_fetches_is_refused_and_nothing_goes_through_it(self):
        self.assertEqual(self.sync().returncode, 0)
        events, aside, sibling = self.app / "stringline/events", self.tmp / "aside", self.tmp / "sibling"
        sibling.mkdir()
        (sibling / "marker").write_text("keep\n")
        lock, derive, preflight = self.lock.read_bytes(), federation.derive, federation.obstacles

        def swapped(*args, **kwargs):
            # As the fetch returns, stringline/events becomes a link to a directory beside the repository.
            result = derive(*args, **kwargs)
            events.rename(aside)
            events.symlink_to(sibling)
            return result

        # Preflight runs again after the fetch; with that check skipped, the write itself refuses the link.
        for again in (True, False):
            with self.subTest(again=again):
                calls = []

                def obstacles(files, root, again=again):
                    calls.append(files)
                    return preflight(files, root) if again or len(calls) == 1 else []

                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(federation, "derive", swapped), \
                        mock.patch.object(federation, "obstacles", obstacles), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    status = run(["sync", "--root", str(self.app)])
                self.assertEqual((status, len(calls)), (1, 2))
                self.assertEqual(stderr.getvalue(), "SL-LOCK-007 stringline/events: is a symlink, which sync does not "
                                 "follow; remove it and run `stringline sync`\n")
                self.assertNotIn("removed", stdout.getvalue())
                self.assertEqual(sorted(path.name for path in sibling.iterdir()), ["marker"])
                self.assertEqual(self.lock.read_bytes(), lock)
                events.unlink()
                aside.rename(events)

    def test_a_pinned_commit_that_is_itself_a_link_has_no_export(self):
        self.sync()
        self.kept = self.state()
        (self.source / "stringline.yaml").write_text(f'stringline: "{PIN}"\nestate: acme/other@{self.rev}\n')
        self.link(commit(self.source, "a link"))
        self.assertKeeps(self.sync(), "SL-SYNC-003", "does not check clean, so it has no export: SL-LINK-001")

    def test_check_judges_columns_and_statuses(self):
        self.uses = [{"dataset": "dataset:commerce/orders", "columns": ["order_id", "shipping_minor"]}, self.USES[1]]
        self.link(self.rev)
        self.assertEqual(self.sync().returncode, 0)
        pass_line = f"check: 2 uses resolve at estate@{self.rev[:12]}; code is not compared with the estate\n"
        self.assertEqual(self.offline("check").stdout, pass_line)
        # A columns edit needs no sync; a column the dataset lacks fails.
        self.uses = [{"dataset": "dataset:commerce/orders", "columns": ["order_id", "refund_minor"]}, self.USES[1]]
        self.link(self.rev)
        result = self.offline("check")
        self.assertFails(result, "SL-USE-001", "stringline.yaml:uses[0].columns[1]: dataset:commerce/orders has no "
                         f"such column at estate@{self.rev[:12]}", 1)
        self.assertEqual(result.stdout, "")
        result = self.offline("check", "--json")
        self.assertEqual((result.returncode, [d["path"] for d in json.loads(result.stdout)]), (1, ["uses[0].columns[1]"]))
        # No message repeats a column it did not find: the finding points at it.
        secret = "https://user:hunter2@example.invalid/columns"
        self.uses = [{"dataset": "dataset:commerce/orders", "columns": [secret]}, self.USES[1]]
        self.link(self.rev)
        for args in (("check",), ("check", "--json")):
            with self.subTest(args):
                result = self.offline(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("uses[0].columns[0]", result.stdout + result.stderr)
                self.assertNotIn("hunter2", result.stdout + result.stderr)
        # A structural error beside a failed use is 2, and both are reported.
        stray = self.app / "stringline/events/stray.json"
        stray.write_text("{}\n")
        result = self.offline("check")
        self.assertFails(result, "SL-LOCK-006", "stringline/events/stray.json: is not in", 2)
        self.assertIn("SL-USE-001", result.stderr)
        stray.unlink()
        # Statuses compare as written: retired fails, deprecated warns, anything else passes.
        self.uses = [{"dataset": "dataset:commerce/orders", "columns": ["order_id"]}, self.USES[1]]
        for status, code, returncode in (("retired", "SL-USE-002", 1), ("deprecated", "SL-USE-003", 0),
                                         ("Retired", None, 0)):
            with self.subTest(status):
                self.edit("contracts/commerce/orders.odcs.yaml", "\nstatus: active\n", f"\nstatus: {status}\n")
                self.link(commit(self.source, status))
                self.assertEqual(self.sync().returncode, 0)
                result = self.offline("check")
                self.assertEqual(result.returncode, returncode, result.stderr)
                if code:
                    self.assertIn(f"{code} stringline.yaml:uses[0]: dataset:commerce/orders is {status} at", result.stderr)
                self.assertEqual(result.stdout, "" if returncode else
                                 pass_line.replace(self.rev[:12], self.pinned[:12]))
                self.edit("contracts/commerce/orders.odcs.yaml", f"\nstatus: {status}\n", "\nstatus: active\n")
        # A used draft event major warns; a retired one fails.
        event = "events/commerce/order.placed.v1.schema.yaml"
        for status, severity, returncode in (("draft", "warning: SL-USE-004", 0), ("retired", "SL-USE-002", 1)):
            with self.subTest(status):
                self.edit(event, "  status: active\n", f"  status: {status}\n")
                self.link(commit(self.source, status))
                self.assertEqual(self.sync().returncode, 0)
                result = self.offline("check")
                self.assertEqual(result.returncode, returncode, result.stderr)
                self.assertIn(f"{severity} stringline.yaml:uses[1]: event:commerce/order.placed v1 is "
                              f"{'a draft' if status == 'draft' else status} at", result.stderr)
                self.edit(event, f"  status: {status}\n", "  status: active\n")
        # A column matches by physical name, then by name: a physical rename that keeps the name passes, the stated
        # limit, and one that loses both fails.
        contract = "contracts/commerce/orders.odcs.yaml"
        self.edit(contract, "{name: shipping_minor, logicalType", "{name: shipping_minor, physicalName: shipping_cents, logicalType")
        self.edit("sinks/bigquery.yaml", "[shipping_minor, shipping_minor]", "[shipping_minor, shipping_cents]")
        self.edit("sinks/schemas/bigquery.order.schema.yaml", "shipping_minor", "shipping_cents")
        self.edit("sinks/fixtures/bigquery/order.basic/expected.json", "shipping_minor", "shipping_cents")
        self.link(commit(self.source, "physical rename"))
        self.assertEqual(self.sync().returncode, 0)
        for listed in ("shipping_cents", "shipping_minor"):
            with self.subTest(listed):
                self.uses = [{"dataset": "dataset:commerce/orders", "columns": [listed]}, self.USES[1]]
                self.link(self.pinned)
                self.assertEqual(self.offline("check").returncode, 0)
        self.edit(contract, "{name: shipping_minor, physicalName", "{name: shipping_total, physicalName")
        self.link(commit(self.source, "logical rename"))
        self.assertEqual(self.sync().returncode, 0)
        self.assertFails(self.offline("check"), "SL-USE-001", "uses[0].columns[0]: dataset:commerce/orders has no "
                         "such column")

    def test_a_lock_sync_did_not_write_is_run_sync(self):
        # A dataset without owner and a column without a personalData label round-trip; the column is unassessed.
        self.edit("contracts/commerce/orders.odcs.yaml", '  - {property: owner, value: "group:default/commerce", vendor: acme}\n', "")
        self.link(commit(self.source, "no owner"))
        self.assertEqual(self.sync().returncode, 0)
        entry = json.loads(self.lock.read_text())["external"]["estate"]
        orders = entry["definitions"]["dataset:commerce/orders"]
        self.assertEqual((orders["owner"], orders["columns"]["customer_id"]["personalData"],
                          orders["columns"]["status"]["personalData"]), (None, "indirect", "unassessed"))
        for result in (self.offline("check"), self.offline("index"), self.sync("--check")):
            self.assertEqual(result.returncode, 0, result.stderr)
        major = entry["definitions"][self.EVENT]["majors"]["1"]

        def lock(definitions=None, sinks=None):
            return dumps({"format": 3, "external": {"estate": entry | {
                "definitions": entry["definitions"] | (definitions or {}), "sinks": entry["sinks"] if sinks is None else sinks}}})

        row = entry["sinks"][0]
        cases = {
            "major key 01": lock({self.EVENT: {"majors": {"01": major}}}),
            "major key 0": lock({self.EVENT: {"majors": {"0": major}}}),
            "no majors": lock({self.EVENT: {"majors": {}}}),
            "missing field": lock({self.EVENT: {"majors": {"1": {k: v for k, v in major.items() if k != "producer"}}}}),
            "uppercase sha256": lock({self.EVENT: {"majors": {"1": major | {"sha256": major["sha256"].upper()}}}}),
            "short sha256": lock({self.EVENT: {"majors": {"1": major | {"sha256": major["sha256"][:40]}}}}),
            "schema body": lock({self.EVENT: {"majors": {"1": major | {"schema": {}}}}}),
            "other status": lock({self.EVENT: {"majors": {"1": major | {"status": "deprecated"}}}}),
            "owner and producer swapped": lock({self.EVENT: {"majors": {"1": major | {
                "owner": major["producer"], "producer": major["owner"]}}}}),
            "major key of 4,301 digits": lock({self.EVENT: {"majors": {"1" * 4301: major}}}),
            "file-only dataset": lock({"dataset:commerce/orders": {"file": orders["file"]}}),
            "non-text contract version": lock({"dataset:commerce/orders": orders | {"version": 1}}),
            "invalid contract digest": lock({"dataset:commerce/orders": orders | {"sha256": "abc"}}),
            "unnamed column": lock({"dataset:commerce/orders": orders | {"columns": {"x": {}}}}),
            # A personal-data label is one of the three, or unassessed.
            **{f"personalData {label!r}": lock({"dataset:commerce/orders": orders | {"columns": orders["columns"] | {
                "status": orders["columns"]["status"] | {"personalData": label}}}})
               for label in (None, "pii", "Direct", {"kind": "indirect"})},
            "group": lock({"group:default/commerce": {"file": "org/catalog-info.yaml", "owner": None, "status": None}}),
            "sink row outside scope": lock(sinks=[row | {"dataset": "dataset:commerce/other"}]),
            "sink row without implemented_by": lock(sinks=[{k: v for k, v in row.items() if k != "implemented_by"}]),
            # The reference kinds the estate's check links: an owner is a group or user, implemented_by a component.
            "dataset owner a component": lock({"dataset:commerce/orders": orders | {"owner": major["producer"]}}),
            "component owner a component": lock({major["producer"]: {"file": "catalog-info.yaml",
                                                                     "owner": major["producer"], "status": None}}),
            "implemented_by a group": lock(sinks=[row | {"implemented_by": major["owner"]}]),
            "file a URL": lock({"dataset:commerce/orders": orders | {"file": "https://user:hunter2@example.invalid/x"}}),
            "major file outside": lock({self.EVENT: {"majors": {"1": major | {"file": "../x.schema.yaml"}}}}),
            # A URI of any scheme, which PurePosixPath reads as a relative path, ".", and a control character.
            "major file a file: URI": lock({self.EVENT: {"majors": {"1": major | {"file": "file:/tmp/EXAMPLE_ONLY.yaml"}}}}),
            "major file a data: URI": lock({self.EVENT: {"majors": {"1": major | {"file": "data:text/plain,EXAMPLE_ONLY"}}}}),
            "file a file: URI": lock({"dataset:commerce/orders": orders | {"file": "file:EXAMPLE_ONLY.odcs.yaml"}}),
            "file .": lock({"dataset:commerce/orders": orders | {"file": "."}}),
            "file with NUL": lock({"dataset:commerce/orders": orders | {"file": "contracts/EXAMPLE_ONLY\x00.odcs.yaml"}}),
            "major file with a newline": lock({self.EVENT: {"majors": {"1": major | {"file": "events/EXAMPLE_ONLY\n.yaml"}}}}),
            # Outside the grammar the export writes: a leading space before a scheme, a C1 control, another
            # extension, a hidden segment.
            "major file after a space": lock({self.EVENT: {"majors": {"1": major | {"file": " data:text/plain,EXAMPLE_ONLY"}}}}),
            "file after a space": lock({"dataset:commerce/orders": orders | {"file": " data:text/plain,EXAMPLE_ONLY"}}),
            "file with a C1 control": lock({"dataset:commerce/orders": orders | {"file": "orders\u0085EXAMPLE_ONLY.yaml"}}),
            "file of another extension": lock({"dataset:commerce/orders": orders | {"file": "contracts/EXAMPLE_ONLY.txt"}}),
            "file in a hidden directory": lock({"dataset:commerce/orders": orders | {"file": ".x/EXAMPLE_ONLY.yaml"}}),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.lock.write_text(text)
                for args, status in ((("check",), 2), (("check", "--json"), 2), (("index",), 1), (("sync", "--check"), 1),
                                     (("sync",), 0)):
                    result = self.run_cli(*args) if args[0] == "sync" else self.offline(*args)
                    self.assertEqual(result.returncode, status, result.stderr)
                    if status:
                        self.assertIn("external.estate is not an entry sync writes; run `stringline sync`",
                                      result.stdout + result.stderr)
                    for value in ("EXAMPLE_ONLY", "hunter2"):
                        self.assertNotIn(value, result.stdout + result.stderr)

    def test_a_schema_with_no_json_form_is_named_by_its_file_alone(self):
        self.assertEqual(self.sync().returncode, 0)
        url, schema = "https://review:EXAMPLE_ONLY@example.invalid/test", "events/commerce/order.placed.v1.schema.yaml"
        plain = "format: date-time}"
        for default in (f'!!set {{"{url}": null}}', f"!!binary {base64.b64encode(url.encode()).decode()}"):
            with self.subTest(default):
                self.edit(schema, plain, f"format: date-time, default: {default}}}")
                rev = commit(self.source, "a default with no JSON form")
                self.link(rev)
                # A lock that holds the new pin, so sync --check reaches the schema too.
                lock = json.loads(self.lock.read_text())
                lock["external"]["estate"]["rev"] = rev
                self.lock.write_text(dumps(lock))
                self.kept = self.state()
                for args in (("--check",), ()):
                    result = self.sync(*args)
                    self.assertKeeps(result, "SL-SYNC-005", f"stringline.yaml:uses[1]: {self.EVENT} v1: {schema} has no "
                                     "JSON form\n")
                    self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)
                self.edit(schema, f"format: date-time, default: {default}}}", plain)

    def test_a_file_sync_cannot_remove_is_named_by_its_grammar_and_the_system_reason(self):
        if os.geteuid() == 0:
            self.skipTest("root removes files from a read-only directory")
        self.assertEqual(self.sync().returncode, 0)
        events = self.app / "stringline/events"
        (events / "data:text,EXAMPLE_ONLY").write_text("{}\n")
        events.chmod(0o555)
        self.addCleanup(events.chmod, 0o755)
        self.kept = self.state()
        check = self.sync("--check")
        self.assertFails(check, "SL-SYNC-004", "(name not shown): is not a file sync writes")
        result = self.sync()
        self.assertKeeps(result, "SL-LOCK-007", "SL-LOCK-007 (name not shown): cannot be removed: Permission denied; fix "
                         "it and run `stringline sync`\n")
        for result in (check, result):
            self.assertNotIn("EXAMPLE_ONLY", result.stdout + result.stderr)
            self.assertNotIn("SL-CLI-002", result.stderr)
        # A system error no command reports itself prints its reason alone, never the path it names.
        failure = PermissionError(errno.EACCES, "Permission denied", "stringline/events/data:text,EXAMPLE_ONLY")
        with mock.patch("stringline.cli.run", side_effect=failure), contextlib.redirect_stderr(io.StringIO()) as stderr, \
                self.assertRaises(SystemExit) as exited:
            stringline.cli.main(["sync"])
        self.assertEqual((exited.exception.code, stderr.getvalue()), (1, "SL-CLI-002 stringline: Permission denied\n"))

    def test_a_manifest_error_names_a_place_and_a_rule(self):
        url, pin = "https://review:EXAMPLE_ONLY@example.invalid/test", f'stringline: "{PIN}"\n'
        estate = f"estate: acme/estate@{self.rev}\n"
        for text, code, marker, rule in (
                (f'{pin}estate: {{url: !!bool "{url}", rev: "{self.rev}"}}\n', "SL-MAN-001", "!!bool",
                 ": cannot read the value as !!bool"),
                (f'{pin}{estate}"{url}": 1\n"{url}": 2\n', "SL-MAN-001", f'"{url}": 2', ": duplicate key"),
                (f"{pin}estate: !<{url}> {{}}\n", "SL-MAN-001", "!<", ""),
                (f'{pin}{estate}verbs: !!int "{url}"\n', "SL-MAN-001", "!!int", ": cannot read the value as !!int"),
                # Escapes past U+10FFFF stop the scanner before any value is built.
                (f'{pin}estate: {{url: "\\U00110000"}}\n', "SL-MAN-001", "00110000", ""),
                (f'{pin}estate: {{url: "\\UFFFFFFFF"}}\n', "SL-MAN-001", "FFFFFFFF", ""),
                (f'stringline: "{url}"\n{estate}', "SL-MAN-002", None, f'Expected stringline: "{PIN}" (major.minor).')):
            message = rule if marker is None else f"invalid YAML at {place(text, marker)}{rule}"
            (self.app / "stringline.yaml").write_text(text)
            for args in (("check",), ("check", "--json"), ("index",), ("sync", "--check"), ("sync",)):
                with self.subTest(text=text, args=args):
                    result = self.run_cli(*args) if args[0] == "sync" else self.offline(*args)
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(code, output)
                    self.assertTrue(message in output or json.dumps(message)[1:-1] in output, output)
                    self.assertNotIn("EXAMPLE_ONLY", output)
                    if args == ("check", "--json"):
                        self.assertEqual({d["file"] for d in json.loads(result.stdout)}, {"stringline.yaml"})

    def test_index_lists_majors_in_numeric_order_and_the_uses_that_name_them(self):
        self.major(2)
        self.major(10)
        self.uses = [{"event": self.EVENT, "major": 10}, {"dataset": "dataset:commerce/orders"},
                     {"event": self.EVENT, "major": 2}, {"event": self.EVENT, "major": 1}]
        self.link(commit(self.source, "majors"))
        self.assertEqual(self.sync().returncode, 0)
        result = self.offline("index")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["definitions"][self.EVENT], {
            "definitions": [f"events/commerce/order.placed.v{major}.schema.yaml" for major in (1, 2, 10)],
            "referenced_by": ["stringline.yaml:uses[0]", "stringline.yaml:uses[2]", "stringline.yaml:uses[3]"],
            "estate": "estate"})
        self.lock.unlink()
        result = self.offline("index")
        self.assertFails(result, "SL-LOCK-001", "no lock; run `stringline sync`")
        self.assertEqual(json.loads(result.stdout)["definitions"], {})

    def test_check_and_sync_check_prove_different_things(self):
        # shipping_minor is a column no sink mapping reads, so the estate's own check passes without it once the sink
        # that lands there stops listing it.
        self.uses = [{"dataset": "dataset:commerce/orders", "columns": ["shipping_minor"]}]
        self.link(self.rev)
        self.assertEqual(self.sync().returncode, 0)
        column = json.loads(self.lock.read_text())["external"]["estate"]["definitions"]["dataset:commerce/orders"][
            "columns"]["shipping_minor"]
        self.edit("sinks/bigquery.yaml", "      - [shipping_minor, shipping_minor]\n", "")
        self.edit("contracts/commerce/orders.odcs.yaml",
                  "      - {name: shipping_minor, logicalType: integer, physicalType: INT64, required: true,\n"
                  "         customProperties: [{property: personalData, value: none, vendor: acme}]}\n", "")
        self.link(commit(self.source, "no shipping"))
        result = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dataset:commerce/orders: column shipping_minor removed", result.stdout)
        self.assertEqual(self.sync("--check").returncode, 0)
        self.assertFails(self.offline("check"), "SL-USE-001", "uses[0].columns[0]: dataset:commerce/orders has no "
                         "such column", 1)
        # Only that column record put back, in canonical JSON: the offline check passes, the derived one does not.
        lock = json.loads(self.lock.read_text())
        lock["external"]["estate"]["definitions"]["dataset:commerce/orders"]["columns"]["shipping_minor"] = column
        self.lock.write_text(dumps(lock))
        self.assertEqual(self.offline("check").returncode, 0)
        self.assertFails(self.sync("--check"), "SL-SYNC-004", "differs from estate at")

    def test_the_summary_names_what_a_linked_repository_reads(self):
        def entry(definitions, sinks=()):
            return {"definitions": definitions, "sinks": list(sinks)}

        orders = {"file": "o", "owner": "group:default/a", "address": ["bigquery:p.d.orders"],
                  "columns": {"id": {"name": "id"}, "gone": {"name": "gone"}}}
        row = {"sink": "crm", "name": "order", "dataset": "dataset:x/orders", "fields": [["id", "a"]]}
        old = entry({"dataset:x/orders": orders, "component:x/old": {"file": "c"}}, [row])
        new = entry({"dataset:x/orders": orders | {"address": [], "columns": {"id": {"name": "ID"}, "new": {"name": "new"}}},
                     "dataset:x/v2": {"file": "v", "owner": "group:default/b", "address": ["bigquery:p.d.orders"]}},
                    [row | {"fields": [["id", "b"]]}, row | {"name": "refund"}])
        self.assertEqual(federation.changes(old, new), [
            "added dataset:x/v2", "removed component:x/old",
            "dataset:x/orders: column gone removed", "dataset:x/orders: column id changed",
            "dataset:x/orders: column new added",
            "bigquery:p.d.orders now resolves to dataset:x/v2 (owner group:default/b), "
            "was dataset:x/orders (owner group:default/a)",
            "sink mapping crm/order (dataset:x/orders) changed", "sink mapping crm/refund (dataset:x/orders) added"])
        self.assertEqual(federation.changes(new, new), [])
        # Statuses, schema digests, and the majors a uses edit adds or removes.
        old = entry({"event:x/e.placed": {"majors": {"1": {"status": "active", "sha256": "a"},
                                                     "2": {"status": "active", "sha256": "b"}}},
                     "dataset:x/orders": orders | {"status": "active"}})
        new = entry({"event:x/e.placed": {"majors": {"2": {"status": "retired", "sha256": "c"},
                                                     "10": {"status": "active", "sha256": "d"}}},
                     "dataset:x/orders": orders | {"status": "deprecated"}})
        self.assertEqual(federation.changes(old, new), [
            "dataset:x/orders: status active -> deprecated", "event:x/e.placed: major 1 removed",
            "event:x/e.placed v2: status active -> retired", "event:x/e.placed v2: schema changed",
            "event:x/e.placed: major 10 added"])

    def test_the_sync_workflow_keeps_the_token_from_unreviewed_input(self):
        data = files("stringline") / "data"
        text = (data / "link/stringline-sync.yml").read_text()
        workflow = yaml.safe_load(text)
        on = workflow[True]  # YAML 1.1 reads the key on as true
        # Never on a pull request: the token only reaches code on the default branch.
        self.assertEqual(sorted(on), ["push", "schedule", "workflow_dispatch"])
        self.assertEqual(on["push"], {"branches": ["main"]})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        job = workflow["jobs"]["sync-check"]
        self.assertEqual(job["environment"], "stringline-sync")
        steps = job["steps"]
        self.assertEqual(steps[0]["with"], {"persist-credentials": False})
        # One secret, the estate token, reaches only the step that runs sync --check.
        self.assertEqual([sorted(step.get("env", {})) for step in steps], [[], [], ["STRINGLINE_ESTATE_TOKEN"]])
        self.assertEqual(text.count("secrets."), 1)
        self.assertTrue(steps[2]["run"].rstrip().endswith("stringline\" sync --check"))
        # Without the secret, as for a public estate, Git sends no empty credentials.
        bin_ = self.tmp / "bin"
        script(bin_ / "uv", f"#!/bin/sh\necho {bin_}\n")
        script(bin_ / "stringline", "#!/bin/sh\nenv | grep ^GIT_CONFIG_ | sort\n")
        environ = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}
        for token, expected in (("", ""), ("t0ken", "GIT_CONFIG_COUNT=1\nGIT_CONFIG_KEY_0=url.https://x-access-token:t0ken@"
                                                     "github.com/.insteadOf\nGIT_CONFIG_VALUE_0=https://github.com/\n")):
            with self.subTest(token=token):
                result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", steps[2]["run"]],
                                        capture_output=True, text=True, env=environ | {
                                            "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
                                            "STRINGLINE_ESTATE_TOKEN": token})
                self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr)

    def test_the_check_workflow_reads_no_secret_and_runs_on_every_pull_request(self):
        text = (files("stringline") / "data/link/stringline-check.yml").read_text()
        workflow = yaml.safe_load(text)
        self.assertEqual(workflow[True], {"push": {"branches": ["main"]}, "pull_request": None})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        job = workflow["jobs"]["check"]
        self.assertNotIn("environment", job)
        self.assertNotIn("secrets.", text)
        self.assertEqual(job["steps"][0]["with"], {"persist-credentials": False})
        self.assertEqual([step.get("env") for step in job["steps"]], [None, None, None])
        self.assertEqual(job["steps"][2]["run"], '"$(uv tool dir --bin)/stringline" check\n')

    def test_both_workflows_install_the_release_or_a_wheel_with_its_digest(self):
        data = files("stringline") / "data"
        jobs = [yaml.safe_load((data / f"link/{name}").read_text())["jobs"][job]
                for name, job in (("stringline-check.yml", "check"), ("stringline-sync.yml", "sync-check"))]
        # The same pins as the estate's workflow and Makefile, and the release these templates ship in.
        estate = yaml.safe_load((data / "template/.github/workflows/stringline.yml").read_text())
        uv = (data / "uv-version.txt").read_text().strip()
        release = stringline.__version__
        # The changelog's newest heading names this release, unless it is still marked unreleased.
        heading = re.search(r"^## ([0-9.]+)(.*)$", (ROOT / "CHANGELOG.md").read_text(), re.MULTILINE)
        if "unreleased" not in heading[2]:
            self.assertEqual(heading[1], release)
        for job in jobs:
            self.assertEqual(job["steps"][0]["uses"], estate["jobs"]["check"]["steps"][0]["uses"])
            self.assertIn(f"pipx install uv=={uv}\n", job["steps"][1]["run"])
            self.assertEqual(job["env"], {"STRINGLINE_SOURCE": f"stringline=={release}",
                                          "STRINGLINE_SHA256": ""})
        install = jobs[0]["steps"][1]["run"]
        self.assertEqual(jobs[1]["steps"][1]["run"], install)
        bin_, log = self.tmp / "bin", self.tmp / "installed"
        for tool in ("pipx", "uv"):
            script(bin_ / tool, f"#!/bin/sh\necho {tool} \"$@\" >> {shlex.quote(str(log))}\n")
        wheel = self.app / "vendor/stringline-0.1.0-py3-none-any.whl"
        wheel.parent.mkdir()
        wheel.write_bytes(b"candidate")
        digest = hashlib.sha256(b"candidate").hexdigest()
        relative = "vendor/stringline-0.1.0-py3-none-any.whl"
        # A wheel outside the checkout with the right digest, named directly or through a link inside it.
        (self.tmp / "outside.whl").write_bytes(b"candidate")
        (self.app / "vendor/link.whl").symlink_to(self.tmp / "outside.whl")
        cases = [(relative, "0" * 64, "does not have the SHA-256 in STRINGLINE_SHA256"),
                 ("../outside.whl", digest, "must be a wheel in this repository"),
                 ("vendor/link.whl", digest, "must be a wheel in this repository"),
                 (relative, "", f"set STRINGLINE_SHA256 to the SHA-256 of {relative}"),
                 (str(wheel), digest, "must be a wheel in this repository"),
                 ("stringline==0.1.0", digest, "must be a wheel in this repository"),
                 (relative, digest, None),
                 ("stringline==0.1.0", "", None)]
        for source, sha256, error in cases:
            with self.subTest(source=source, sha256=sha256):
                log.unlink(missing_ok=True)
                result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", install],
                                        cwd=self.app, capture_output=True, text=True, env=os.environ | {
                                            "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
                                            "STRINGLINE_SOURCE": source, "STRINGLINE_SHA256": sha256})
                if error:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(error, result.stderr)
                    self.assertFalse(log.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    # The wheel installs from the path its digest was checked at.
                    installed = wheel.resolve() if source == relative else source
                    self.assertEqual(log.read_text(), f"pipx install uv=={uv}\nuv tool install --from {installed} stringline\n")


class Agents(unittest.TestCase):
    """Runs `stringline agents install` with a temporary HOME, so the real skill directories stay untouched."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home, self.repo = self.tmp / "home", self.tmp / "repo"
        self.home.mkdir()
        self.repo.mkdir()
        self.agents_md = self.repo / "AGENTS.md"
        self.skill = files("stringline").joinpath("data", "skill", "stringline", "SKILL.md").read_text()

    def stringline(self, *args, env=None):
        environment = {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"}
        return subprocess.run([sys.executable, "-m", "stringline.cli", *args], cwd=self.repo, capture_output=True,
                              text=True, env=environment | {"HOME": str(self.home)} | (env or {}))

    def install(self, *args, env=None):
        return self.stringline("agents", "install", *args, env=env)

    def files(self):
        return sorted(str(path.relative_to(self.tmp)) for path in self.tmp.rglob("*"))

    def test_skill_frontmatter_follows_the_agent_skills_spec(self):
        _, frontmatter, body = self.skill.split("---\n", 2)
        meta = yaml.safe_load(frontmatter)
        self.assertEqual(meta["name"], "stringline")  # the directory it installs into
        self.assertLessEqual(len(meta["description"]), 1024)
        self.assertNotIn("Stringline estate", meta["description"])  # when to use it; the body says how
        self.assertIn("`stringline index`, which prints declared IDs and their incoming references", " ".join(body.split()))
        self.assertIn("## Not checked automatically yet", body)

    def test_global_install_reinstall_and_check(self):
        skills = [self.home / ".agents/skills/stringline/SKILL.md", self.home / ".claude/skills/stringline/SKILL.md"]
        result = self.install("--global", "--check")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.splitlines(), [f"agents: {skills[0]} is missing", f"agents: {skills[1]} is missing",
                                                      "agents: run `stringline agents install --global`"])
        self.assertEqual(self.files(), ["home", "repo"])
        for _ in range(2):  # install, then reinstall in place
            result = self.install("--global")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([path.read_text() for path in skills], [self.skill, self.skill])
        self.assertEqual(result.stdout.splitlines(), [f"agents: {path} is current" for path in skills])
        self.assertEqual(self.install("--global", "--check").returncode, 0)
        skills[1].write_text(self.skill.replace("estate", "state"))
        result = self.install("--global", "--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"agents: {skills[1]} differs from Stringline {stringline.__version__}", result.stderr)
        self.assertEqual(skills[1].read_text(), self.skill.replace("estate", "state"))
        self.assertEqual(self.install("--global").stdout, f"agents: {skills[0]} is current\nagents: wrote {skills[1]}\n")
        self.assertEqual(skills[1].read_text(), self.skill)
        self.assertEqual(os.listdir(self.repo), [])

    def test_global_install_follows_claude_config_dir(self):
        config = self.tmp / "claude-work"
        result = self.install("--global", env={"CLAUDE_CONFIG_DIR": str(config)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((config / "skills/stringline/SKILL.md").read_text(), self.skill)
        self.assertFalse((self.home / ".claude").exists())

    def test_claude_config_dir_expands_a_tilde(self):
        environment = {"CLAUDE_CONFIG_DIR": "~/claude-work"}
        result = self.install("--global", env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "claude-work/skills/stringline/SKILL.md").read_text(), self.skill)
        self.assertEqual(self.install("--global", "--check", env=environment).returncode, 0)
        self.assertEqual(os.listdir(self.repo), [])  # the working directory, where a literal ~ would land

    def test_repo_install_creates_agents_md(self):
        result = self.install("--repo")  # DIR defaults to the current directory
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.agents_md.read_text(), "# Agents\n\n" + agents.BLOCK)
        for name in (".agents", ".claude"):
            self.assertEqual((self.repo / name / "skills/stringline/SKILL.md").read_text(), self.skill)
        self.assertEqual(sorted(os.listdir(self.repo)), [".agents", ".claude", "AGENTS.md"])  # no CLAUDE.md
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(self.install("--repo", "--check").returncode, 0)

    def test_repo_install_names_a_producers_estate(self):
        result = self.install("--repo", "--estate", "acme/data-estate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.agents_md.read_text(), "# Agents\n\n" + agents.BLOCK.replace(
            "\n<!-- stringline:end", "\nThis repository's Stringline estate is `acme/data-estate`.\n<!-- stringline:end"))
        self.assertEqual(self.install("--repo", "--estate", "acme/data-estate", "--check").returncode, 0)
        # The block follows the flags, and the suggested command repeats them.
        self.assertIn("AGENTS.md differs from Stringline", self.install("--repo", "--check").stderr)
        result = self.install("--repo", "--estate", "acme/other", "--check")
        self.assertEqual(result.stderr.splitlines()[-1], "agents: run `stringline agents install --repo . --estate acme/other`")
        # A rejected value is never printed: a URL in it may carry a token.
        for value in ("acme", "acme/data-estate/semantic", "https://github.com/acme/data-estate", "acme/data estate",
                      "https://x-access-token:secret@github.com/acme/data-estate", "--bad/repo", "acme/.", "acme/..",
                      "acme_/data-estate"):
            result = self.install("--repo", f"--estate={value}")
            self.assertEqual(result.returncode, 2, value)
            self.assertIn("--estate takes OWNER/REPO, such as acme/data-estate\n", result.stderr)
            self.assertNotIn(value, result.stderr.replace("such as acme/data-estate", ""))
        result = self.install("--global", "--estate", "acme/data-estate")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--estate needs --repo", result.stderr)

    def test_repo_install_without_the_skill_writes_agents_md_alone(self):
        # A repository that ships skills of its own keeps Stringline's out of them.
        result = self.install("--repo", "--no-skill")
        self.assertEqual((result.returncode, result.stdout), (0, "agents: wrote AGENTS.md\n"), result.stderr)
        self.assertEqual(os.listdir(self.repo), ["AGENTS.md"])
        self.assertEqual(self.agents_md.read_text(), "# Agents\n\n" + agents.BLOCK)
        self.assertEqual(self.install("--repo", "--no-skill", "--check").returncode, 0)
        self.assertIn("agents: .agents/skills/stringline/SKILL.md is missing", self.install("--repo", "--check").stderr)
        self.agents_md.write_text("# Agents\n")
        result = self.install("--repo", "--no-skill", "--check")
        self.assertEqual(result.stderr.splitlines(), ["agents: AGENTS.md has no stringline block",
                                                      "agents: run `stringline agents install --repo . --no-skill`"])
        result = self.install("--global", "--no-skill")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--no-skill needs --repo", result.stderr)

    def test_repo_install_keeps_the_rest_of_agents_md(self):
        # CRLF lines, no final newline, a stale block from another release and text after it.
        before, after = "# Repo\r\n\r\nNo final newline.", "\r\nEstate: github.com/acme/estate\r\n"
        block = agents.BLOCK.replace("\n", "\r\n")
        stale = block.replace("(managed by", "(written by").replace("then implement", "then build")
        self.agents_md.write_bytes(before.encode())
        self.agents_md.chmod(0o640)
        result = self.install("--repo", str(self.repo), "--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("agents: AGENTS.md has no stringline block", result.stderr)
        self.assertEqual(self.files(), ["home", "repo", "repo/AGENTS.md"])
        self.assertEqual(self.install("--repo", str(self.repo)).returncode, 0)
        self.assertEqual(self.agents_md.read_bytes().decode(), before + "\r\n\r\n" + block)
        self.agents_md.write_bytes((before + "\r\n\r\n" + stale + after).encode())
        result = self.install("--repo", str(self.repo), "--check")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.splitlines()[0], f"agents: AGENTS.md differs from Stringline {stringline.__version__}")
        self.assertEqual(self.agents_md.read_bytes().decode(), before + "\r\n\r\n" + stale + after)
        for _ in range(2):  # update, then reinstall in place
            self.assertEqual(self.install("--repo", str(self.repo)).returncode, 0)
            self.assertEqual(self.agents_md.read_bytes().decode(), before + "\r\n\r\n" + block + after)
        self.assertEqual(stat.S_IMODE(self.agents_md.stat().st_mode), 0o640)
        self.assertEqual(self.install("--repo", str(self.repo), "--check").returncode, 0)
        self.assertEqual([name for name in os.listdir(self.repo) if name.endswith(".tmp")], [])

    def test_the_suggested_command_works_for_any_path(self):
        repo = self.tmp / "my repo's agents"
        repo.mkdir()
        result = self.install("--repo", str(repo), "--check")
        self.assertEqual(result.returncode, 1)
        command = re.fullmatch(r"agents: run `stringline (.*)`", result.stderr.splitlines()[-1])[1]
        stringline_ = f"{shlex.quote(sys.executable)} -m stringline.cli"
        # Run where it was suggested: it names the repository relative to there, so it prints no local path.
        self.assertNotIn(str(self.tmp), command)
        result = subprocess.run(["sh", "-c", f"{stringline_} {command} && {stringline_} {command} --check"],
                                cwd=self.repo, capture_output=True, text=True, env=os.environ | {"HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(os.listdir(repo)), [".agents", ".claude", "AGENTS.md"])

    def test_crlf_checkouts(self):
        # A CRLF checkout of a current install is current, and stays CRLF.
        self.assertEqual(self.install("--repo").returncode, 0)
        paths = [self.repo / ".agents" / agents.SKILL, self.repo / ".claude" / agents.SKILL, self.agents_md]
        for path in paths:
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        crlf = {path: path.read_bytes() for path in paths}
        for check in (["--check"], []):
            result = self.install("--repo", *check)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "".join(f"agents: {path.relative_to(self.repo)} is current\n" for path in paths))
            self.assertEqual({path: path.read_bytes() for path in paths}, crlf)
        # The block goes into a CRLF file with CRLF and one blank line before it.
        block = agents.BLOCK.replace("\n", "\r\n").encode()
        for text in (b"# Intro\r\n\r\n", b"# Intro\r\n", b"# Intro\r\n\r\nNo final newline."):
            with self.subTest(text):
                self.agents_md.write_bytes(text)
                self.assertEqual(self.install("--repo").returncode, 0)
                self.assertEqual(self.agents_md.read_bytes(), text.rstrip(b"\r\n") + b"\r\n\r\n" + block)

    def test_malformed_markers_change_nothing(self):
        begin, *_, end = agents.BLOCK.splitlines(keepends=True)
        for text in (begin, end, end + begin, agents.BLOCK + agents.BLOCK, begin + begin + end):
            with self.subTest(text):
                self.agents_md.write_text(text)
                for check in ([], ["--check"]):
                    result = self.install("--repo", *check)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("AGENTS.md: expected one <!-- stringline:begin ... <!-- stringline:end block", result.stderr)
                    self.assertEqual(self.agents_md.read_text(), text)
                    self.assertEqual(os.listdir(self.repo), ["AGENTS.md"])

    def test_only_whole_line_markers_count(self):
        begin, *body, end = agents.BLOCK.splitlines(keepends=True)
        # Text after a marker, or an indented marker, is refused and changes nothing.
        for text in ("# Repo\n\n" + begin + "".join(body) + end.replace(" -->", " --> Keep this instruction."),
                     "# Repo\n\n" + begin.replace(" -->", " --> Keep this too.") + "".join(body) + end,
                     "# Repo\n\n" + "".join("  " + line for line in agents.BLOCK.splitlines(keepends=True))):
            with self.subTest(text):
                self.agents_md.write_bytes(text.encode())
                for check in ([], ["--check"]):
                    result = self.install("--repo", *check)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("each marker on a line of its own", result.stderr)
                    self.assertEqual(self.agents_md.read_bytes(), text.encode())
                    self.assertEqual(os.listdir(self.repo), ["AGENTS.md"])
        # Look-alike comments and inline mentions are not markers: the block is added and they stay.
        text = ("# Repo\n\n<!-- stringline:beginner note -->\nKeep this line.\n<!-- stringline:endpoint docs -->\n\n"
                "Blocks start with `<!-- stringline:begin`.\n")
        self.agents_md.write_text(text)
        result = self.install("--repo", "--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("agents: AGENTS.md has no stringline block", result.stderr)
        self.assertEqual(self.install("--repo").returncode, 0)
        self.assertEqual(self.agents_md.read_text(), text + "\n" + agents.BLOCK)
        self.assertEqual(self.install("--repo", "--check").returncode, 0)

    def test_claude_config_dir_follows_the_filesystem(self):
        # alias/.. is the parent of what alias points at, not HOME.
        (self.tmp / "other/sub").mkdir(parents=True)
        (self.home / "alias").symlink_to("../other/sub")
        selected, keep = self.tmp / "other/claude" / agents.SKILL, self.home / "claude" / agents.SKILL
        for path, text in ((selected, "selected\n"), (keep, "keep\n")):
            path.parent.mkdir(parents=True)
            path.write_text(text)
        environment = {"CLAUDE_CONFIG_DIR": f"{self.home}/alias/../claude"}
        result = self.install("--global", env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((selected.read_text(), keep.read_text()), (self.skill, "keep\n"))
        self.assertEqual(self.install("--global", "--check", env=environment).returncode, 0)

    def test_install_refuses_any_link_below_its_root(self):
        skill = str(agents.SKILL)
        # skillshare links each skill into a Git repository of its own, like this one; current is still refused.
        source = self.tmp / "agent-env/skills/stringline"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(self.skill)
        subprocess.run(["git", "init", "-q", str(self.tmp / "agent-env")], check=True)
        (self.tmp / "outside").mkdir()
        (self.tmp / "outside/AGENTS.md").write_text("# Outside\n")
        # (--repo or --global, {link: what it points at}, --check status); install names the first link. The global
        # skills read current through their links; each repository lacks a current AGENTS.md or .claude copy.
        cases = (
            ("--repo", {".claude/skills/stringline": str(source)}, 1),
            ("--global", {".claude/skills/stringline": str(source)}, 0),
            ("--global", {".agents/skills/stringline": str(source), ".claude/skills/stringline": str(source)}, 0),
            ("--repo", {".claude/skills": "../.agents/skills"}, 1),  # one skill directory for both agents
            ("--global", {".claude/skills": "../.agents/skills"}, 0),
            ("--repo", {f".agents/{skill}": "../../../AGENTS.md"}, 1),
            ("--repo", {"AGENTS.md": "CLAUDE.md"}, 1),
            ("--repo", {"AGENTS.md": "docs/agents.md"}, 1),  # even within the repository
            ("--repo", {"AGENTS.md": "../outside/AGENTS.md"}, 1),
            ("--repo", {"AGENTS.md": "missing/../README.md"}, 1),
            ("--repo", {".claude/skills": "gone/../../.agents/skills"}, 1),
            ("--repo", {"AGENTS.md": ".agents/skills/stringline/skill.md"}, 1),  # the skill, on a case-insensitive disk
            ("--repo", {"AGENTS.md": ".claude/skills/stringline"}, 1),  # a directory
            ("--repo", {".claude": ".claude"}, 1),
            ("--repo", {"AGENTS.md": "AGENTS.md"}, 1),
        )
        for number, (mode, links, check_status) in enumerate(cases):
            with self.subTest(mode=mode, links=links):
                root = self.tmp / f"case{number}"  # the repository, or HOME
                for name, text in (("CLAUDE.md", "# Claude\n"), ("README.md", "# Readme\n"), ("docs/agents.md", "# Docs\n"),
                                   (f".agents/{skill}", self.skill)):
                    if not any(name.startswith(link) for link in links):
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_text(text)
                for link, points_at in links.items():
                    (root / link).parent.mkdir(parents=True, exist_ok=True)
                    (root / link).symlink_to(points_at)
                args, env = ([mode], {"HOME": str(root)}) if mode == "--global" else ([mode, str(root)], None)
                before = snapshot(self.tmp)
                result = self.install(*args, env=env)
                self.assertEqual(result.returncode, 1)
                link, points_at = next(iter(links.items()))
                # A repository's files are named relative to it, and a place outside it is not named.
                target = Path(os.path.normpath((root / link).parent / points_at))
                named = ((root / link, (root / link).parent / points_at) if mode == "--global" else
                         (link, target.relative_to(root) if target.is_relative_to(root) else "a file outside the repository"))
                self.assertEqual(result.stderr, f"SL-CLI-001 stringline: {named[0]} links to {named[1]}; "
                                                "install writes real files only, so update the source there or "
                                                "replace the link with a real file\n")
                self.assertEqual(snapshot(self.tmp), before)
                result = self.install(*args, "--check", env=env)  # reads through the link
                self.assertEqual(result.returncode, check_status, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("agents: run", result.stderr)
                self.assertEqual(snapshot(self.tmp), before)

    def test_global_tool_directories_may_be_links(self):
        # A dotfiles setup links a whole tool directory: that is the root, and install writes below it.
        dotfiles = self.tmp / "dotfiles"
        for name in ("agents", "claude", "claude-work", "claude-shared"):
            (dotfiles / name).mkdir(parents=True)
        (self.home / ".agents").symlink_to(dotfiles / "agents")
        (self.home / ".claude").symlink_to("../dotfiles/claude")
        (self.tmp / "claude-work").symlink_to("dotfiles/claude-work")
        for config, claude in ((None, "claude"), (str(self.tmp / "claude-work"), "claude-work")):
            with self.subTest(config):
                env = {"CLAUDE_CONFIG_DIR": config} if config else None
                for check in ([], ["--check"]):
                    result = self.install("--global", *check, env=env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                skills = [dotfiles / "agents" / agents.SKILL, dotfiles / claude / agents.SKILL]
                self.assertEqual([path.read_text() for path in skills], [self.skill] * 2)
        self.assertEqual([os.readlink(self.home / ".claude"), os.readlink(self.tmp / "claude-work")],
                         ["../dotfiles/claude", "dotfiles/claude-work"])
        # Below a tool's directory the rule holds: skillshare's per-skill link is still refused.
        source = self.tmp / "agent-env/skills/stringline"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(self.skill)
        link = dotfiles / "claude-shared/skills/stringline"
        link.parent.mkdir()
        link.symlink_to(source)
        (self.tmp / "claude-shared").symlink_to("dotfiles/claude-shared")
        before = snapshot(self.tmp)
        result = self.install("--global", env={"CLAUDE_CONFIG_DIR": str(self.tmp / "claude-shared")})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"SL-CLI-001 stringline: {link} links to {source}; install writes real files only, so "
                                        "update the source there or replace the link with a real file\n")
        self.assertEqual(snapshot(self.tmp), before)

    def test_tool_directories_are_looked_up_as_given(self):
        # realpath() takes x/.. as the directory holding x, but no agent gets through a closed directory or a file.
        for path in (self.tmp / "outside" / agents.SKILL, self.home / "claude" / agents.SKILL):
            path.parent.mkdir(parents=True)
            path.write_text("keep\n")
        (self.home / "closed").mkdir(mode=0o000)
        self.addCleanup((self.home / "closed").chmod, 0o755)
        (self.home / "file").write_text("# A file\n")
        for points_at, error in (("closed/../../outside", "Permission denied"), ("file/../claude", "Not a directory")):
            with self.subTest(points_at):
                (self.home / ".claude").unlink(missing_ok=True)
                (self.home / ".claude").symlink_to(points_at)
                before = snapshot(self.tmp)
                for check in ([], ["--check"]):
                    result = self.install("--global", *check)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stderr, f"SL-CLI-001 stringline: {self.home}/.claude: {error}\n")
                self.assertEqual(snapshot(self.tmp), before)

    def test_targets_may_not_collide(self):
        (self.home / ".agents/skills/stringline").mkdir(parents=True)
        skill = self.home / ".agents" / agents.SKILL
        # The same file, or a file the other target needs as a directory.
        for config in ("~/.agents", f"~/.agents/{agents.SKILL}"):
            with self.subTest(config):
                before = snapshot(self.tmp)
                result = self.install("--global", env={"CLAUDE_CONFIG_DIR": config})
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, f"SL-CLI-001 stringline: {skill} and {self.home / config[2:] / agents.SKILL} "
                                                "would be one file, or one inside the other\n")
                self.assertEqual(snapshot(self.tmp), before)
        # Check only reads, so one current file behind both roots passes; install still refuses to write it twice.
        skill.write_text(self.skill)
        (self.home / ".claude").symlink_to(".agents")
        result = self.install("--global", "--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"agents: {skill} is current\n" * 2)
        result = self.install("--global")
        self.assertEqual(result.returncode, 1)
        self.assertIn("would be one file, or one inside the other", result.stderr)
        # A missing or stale file behind both fails check with no hint to run the install that refuses.
        for state in ("stale", "missing"):
            with self.subTest(state):
                if state == "stale":
                    skill.write_text(self.skill.replace("estate", "state"))
                else:
                    skill.unlink()
                result = self.install("--global", "--check")
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("agents: run", result.stderr)

    def test_global_install_refuses_file_needed_as_directory_through_alias(self):
        skill = self.home / ".agents" / agents.SKILL
        skill.parent.mkdir(parents=True)
        alias = self.home / ".AGENTS"
        if not alias.is_dir():
            self.skipTest("requires a case-insensitive volume")
        self.assertTrue(alias.samefile(self.home / ".agents"))
        before = snapshot(self.home)

        config = alias / agents.SKILL
        upper_env = {"CLAUDE_CONFIG_DIR": str(config)}
        result = self.install("--global", "--check", env=upper_env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("agents: run", result.stderr)
        self.assertEqual(snapshot(self.home), before)

        for leaf in ("SKILL.md", "skill.md"):
            result = self.install("--global", env={"CLAUDE_CONFIG_DIR": str(config.with_name(leaf))})
            with self.subTest(leaf=leaf, check="snapshot"):
                self.assertEqual(snapshot(self.home), before)
            with self.subTest(leaf=leaf, check="diagnostic"):
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stderr.startswith("SL-CLI-001 "), result.stderr)
                if leaf == "SKILL.md":
                    self.assertIn("would be one file, or one inside the other", result.stderr)
                else:
                    self.assertIn(str(config.with_name(leaf) / agents.SKILL), result.stderr)

    def test_install_rolls_back_overwritten_and_created_files(self):
        skill = self.repo / ".agents" / agents.SKILL
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"# Old skill\r\n")
        skill.chmod(0o640)
        self.agents_md.write_bytes(b"# Old instructions\r\n")
        before = snapshot(self.repo)
        replace = os.replace

        def fail_final_write(source, target):
            if target == self.agents_md and source.suffix == ".tmp":
                # The earlier replacement and directory creation use the real filesystem.
                self.assertEqual(skill.read_text(), self.skill)
                self.assertTrue((self.repo / ".claude" / agents.SKILL).is_file())
                self.assertFalse(self.agents_md.exists())
                raise OSError(errno.ENOSPC, "No space left on device")
            return replace(source, target)

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("stringline.agents.os.replace", side_effect=fail_final_write), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as raised:
            main(["agents", "install", "--repo", str(self.repo)])
        with self.subTest("snapshot"):
            self.assertEqual(snapshot(self.repo), before)
        with self.subTest("diagnostic"):
            self.assertEqual(raised.exception.code, 1)
            self.assertEqual(stderr.getvalue(), "SL-CLI-001 stringline: AGENTS.md: No space left on device\n")
            self.assertEqual(stdout.getvalue(), "")

    def test_install_restores_original_under_file_size_limit(self):
        try:
            import resource
            import signal
        except ImportError:
            self.skipTest("requires resource limits")
        if not hasattr(resource, "RLIMIT_FSIZE") or not hasattr(signal, "SIGXFSZ"):
            self.skipTest("requires RLIMIT_FSIZE and SIGXFSZ")
        limit = len(self.skill.encode("utf-8")) + 512
        _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
        if hard_limit != resource.RLIM_INFINITY and hard_limit < limit:
            self.skipTest("hard file size limit is too low to install the skill")
        skill = self.repo / ".agents" / agents.SKILL
        skill.parent.mkdir(parents=True)
        original = b"o" * (limit + 1024) + b"\r\n"
        skill.write_bytes(original)
        skill.chmod(0o640)
        self.agents_md.write_bytes(b"A" * (limit - 1) + b"\n")
        inode = skill.stat().st_ino
        before = snapshot(self.repo)
        command = """
import resource
import signal
import sys
from stringline.cli import main

limit = int(sys.argv[1])
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
main(["agents", "install", "--repo", "."])
"""
        result = subprocess.run([sys.executable, "-c", command, str(limit)], cwd=self.repo,
                                capture_output=True, text=True, env=os.environ | {"STRINGLINE_DEBUG": "1"})
        self.assertEqual(result.returncode, 1, result.stderr)
        with self.subTest("original file"):
            self.assertEqual(skill.read_bytes(), original)
            self.assertEqual(skill.stat().st_ino, inode)
            self.assertEqual(snapshot(self.repo), before)
        with self.subTest("diagnostic"):
            self.assertEqual(result.stderr, "SL-CLI-001 stringline: AGENTS.md: File too large\n")
            self.assertEqual(result.stdout, "")

    def test_check_reads_through_links(self):
        # Both personal copies link into another Git repository, as skillshare sets them up.
        source = self.tmp / "agent-env/skills/stringline"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(self.skill)
        links = [self.home / name / "skills/stringline" for name in agents.SKILL_DIRS]
        for link in links:
            link.parent.mkdir(parents=True)
            link.symlink_to(source)
        result = self.install("--global", "--check")
        self.assertEqual(result.returncode, 0, result.stderr)  # current, wherever it lives
        self.assertEqual(result.stdout, "".join(f"agents: {link}/SKILL.md is current\n" for link in links))
        # Drift or bytes that are not text behind a link: name where to update it, and offer no install, which would refuse.
        for content, state in ((self.skill.replace("estate", "state").encode(), f"differs from Stringline {stringline.__version__}"),
                               (b"\xff", "is not UTF-8 text")):
            with self.subTest(state):
                (source / "SKILL.md").write_bytes(content)
                before = snapshot(self.tmp)
                result = self.install("--global", "--check")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "".join(f"agents: {link}/SKILL.md {state}; {link} links to {source}, "
                                                        "so update the source there\n" for link in links))
                self.assertEqual(snapshot(self.tmp), before)
        (source / "SKILL.md").write_text(self.skill)
        # A repository's AGENTS.md that links outside it.
        self.assertEqual(self.install("--repo").returncode, 0)
        outside = self.tmp / "outside/AGENTS.md"
        outside.parent.mkdir()
        outside.write_bytes(self.agents_md.read_bytes())
        self.agents_md.unlink()
        self.agents_md.symlink_to(outside)
        self.assertEqual(self.install("--repo", "--check").returncode, 0)
        outside.write_text("# Outside\n")
        result = self.install("--repo", "--check")
        self.assertEqual(result.returncode, 1)
        # A place outside the repository is not named.
        self.assertEqual(result.stderr, "agents: AGENTS.md has no stringline block; AGENTS.md links to a file outside "
                                        "the repository, so update the source there\n")
        # Any link makes install refuse, so check offers it for none of the other files either.
        skill = self.tmp / "linked/.claude" / agents.SKILL
        skill.parent.parent.mkdir(parents=True)
        skill.parent.symlink_to(source)
        result = self.install("--repo", str(self.tmp / "linked"), "--check")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, f"agents: .agents/{agents.SKILL} is missing\nagents: AGENTS.md is missing\n")
        # A linked parent that is a file, and malformed markers behind a link, are listed with the rest.
        repo = self.tmp / "malformed"
        (repo / ".agents" / agents.SKILL).parent.mkdir(parents=True)
        (repo / ".agents" / agents.SKILL).write_text(self.skill)
        (repo / "CLAUDE.md").write_text("# Claude\n")
        (repo / ".claude").mkdir()
        (repo / ".claude/skills").symlink_to("../CLAUDE.md")
        (self.tmp / "malformed.md").write_text("<!-- stringline:begin -->\n")
        (repo / "AGENTS.md").symlink_to("../malformed.md")
        result = self.install("--repo", str(repo), "--check")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, f"agents: .agents/{agents.SKILL} is current\n")
        self.assertEqual(result.stderr.splitlines(), [
            "agents: .claude/skills is not a directory; .claude/skills links to CLAUDE.md, so update the source there",
            "agents: AGENTS.md: expected one <!-- stringline:begin ... <!-- stringline:end block, each marker on a "
            "line of its own; fix the markers by hand; AGENTS.md links to a file outside the repository, so update the "
            "source there"])

    def test_install_refuses_before_its_first_write(self):
        cases = (  # (set up, refusal)
            (lambda repo: (repo / ".claude").write_text("# Not a directory\n"), ".claude is not a directory"),
            (lambda repo: (repo / ".claude").mkdir(mode=0o555), ".claude is not writable"),
            (lambda repo: ((repo / "AGENTS.md").write_text("# Repo\n"), (repo / "AGENTS.md").chmod(0o444)),
             "AGENTS.md is read-only"),
        )
        for number, (set_up, refusal) in enumerate(cases):
            with self.subTest(refusal):
                repo = self.tmp / f"case{number}"
                repo.mkdir()
                set_up(repo)
                self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(repo)])
                before = snapshot(repo)
                result = self.install("--repo", str(repo))
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, f"SL-CLI-001 stringline: {refusal}\n")
                self.assertEqual(snapshot(repo), before)
        # Checks and installs that change nothing still work on a read-only tree.
        self.assertEqual(self.install("--repo").returncode, 0)
        self.assertEqual(subprocess.run(["chmod", "-R", "a-w", str(self.repo)]).returncode, 0)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.repo)])
        for check in ([], ["--check"]):
            result = self.install("--repo", *check)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count(" is current\n"), 3)

    def test_docs_name_the_mode_and_the_upgrade_step(self):
        root = Path(__file__).parents[1]
        template = files("stringline").joinpath("data", "template", "AGENTS.md").read_text()
        docs = {str(path): path.read_text() for path in [root / "README.md", root / "CHANGELOG.md", *root.glob("docs/*.md")]}
        for name, text in [*docs.items(), ("template AGENTS.md", template)]:
            for arguments in re.findall(r"`stringline agents install([^`]*)`", text):
                self.assertRegex(arguments, r"^ --(global|repo)\b", name)
        for text in (template, docs[str(root / "docs/versioning.md")]):
            self.assertIn("Run `stringline init --update` with the new release", text)
            self.assertIn("`stringline agents install --global`", text)
        self.assertIn("refuses a symlinked destination: if another tool manages the skill directory with symlinks, put "
                      "the skill in that tool's source instead.", " ".join(docs[str(root / "docs/reference.md")].split()))

    def test_arguments(self):
        for args, message in ((["agents", "install"], "one of the arguments --global --repo is required"),
                              (["agents", "install", "--global", "--repo"], "not allowed with argument --global"),
                              (["--root", ".", "agents", "install", "--global"], "--root does not apply to agents")):
            result = self.stringline(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn(message, result.stderr)
        result = self.install("--repo", str(self.tmp / "missing"))
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"--repo {self.tmp / 'missing'} is not a directory", result.stderr)
        self.assertEqual(self.files(), ["home", "repo"])


if __name__ == "__main__":
    unittest.main()
