"""Link a repository to an estate at a pinned commit: the estate pin, uses, stringline.lock.json, the schemas and
contracts beside it, sync and the offline check."""
from collections import Counter, defaultdict
import contextlib
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit

from .checker import (CONTROL_FILES, Estate, OWNER, OWNER_FILES, UNASSESSED, WORKFLOW, check as check_estate,
                      dumps, reference, unwritable)
from .diagnostics import Diagnostic, InputError, Invalid, git_failure, reason
from .event_schema import LABELS, cleaned, resolved

LOCK = Path("stringline.lock.json")
FILES = Path("stringline")
EVENTS, CONTRACTS = FILES / "events", FILES / "contracts"
MANAGED = (EVENTS, CONTRACTS)
# Format 3 adds the ODCS version and the digest of each used dataset's contract.
FORMAT = 3
# sync writes no value inside more than seven objects and arrays; a lock with one inside this many is not read.
DEPTH = 64
# A linked repository pins one estate, named by this alias in the lock and in --from.
ALIAS = "estate"
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9](?:-?[A-Za-z0-9])*/(?!\.\.?$)[A-Za-z0-9._-]+")
SCHEMES = ("https", "ssh", "file")
# An estate directory as stringline.yaml writes it: no ':', '@' or '%', so no URL or credential passes for one.
DIRECTORY = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?")
# The grammars of what Stringline prints as written, by kind, and what it prints for any other value: a lock, an
# estate and a file name may hold anything, a URL with a secret too. A file is what the export names; an ID is judged
# by reference().
SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
PLAIN = {"word": (re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*"), "(not shown)"), "id": (None, "(not shown)"),
         "version": (re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}"), "(not shown)"),
         "file": (re.compile(rf"(?:{SEGMENT}/)*{SEGMENT}\.(?:yaml|yml|json|cedar|md)"), "(name not shown)"),
         "path": (re.compile(rf"{SEGMENT}(?:/{SEGMENT})*"), "(name not shown)"),
         "address": (re.compile(r"bigquery:[a-z][a-z0-9-]*\.[A-Za-z0-9_]+\.[A-Za-z0-9_-]+"), "(address not shown)")}
# What identifies a lock entry's commit and estate directory, and what sync derives there.
SOURCE = ("repo", "url", "rev", "path")
FACTS = ("committed", "stringline", "org", "definitions", "sinks")
# The fields of each kind of locked ID, and of an event major, a column and a sink mapping, as sync writes them.
FIELDS = {"component": {"file", "owner", "status"}, "dataset": {"file", "owner", "status", "address", "columns", "version", "sha256"},
          "event": {"majors"}}
MAJOR_FIELDS = {"file", "title", "owner", "producer", "status", "sha256"}
COLUMN = {"name", "logicalType", "physicalType", "required", "personalData"}
ROW = {"sink", "name", "dataset", "implemented_by", "fields"}
MAJOR, DIGEST = re.compile(r"[1-9][0-9]*"), re.compile(r"[0-9a-f]{64}")
DIALECT = "https://json-schema.org/draft/2020-12/schema"
LINKED = "is a symlink, which sync does not follow; remove it and run `stringline sync`"
NOT_REGULAR = "is not a regular file; move it away and run `stringline sync`"
# Variables that point Git at another repository; sync uses a scratch repository of its own.
REPOSITORY = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES")


def pinned(settings):
    """The estate stringline.yaml pins, as {repo | url, rev, path}; Invalid if it pins none this release reads."""
    if settings.get("external", {}) != {}:
        raise Invalid("a linked repository pins one estate; external is not supported there yet", "stringline.yaml",
                      "SL-MAN-005")
    component = settings.get("component")
    if component is not None and (reference(component) or ("",))[0] != "component":
        raise Invalid("component must be a component ID, e.g. component:<namespace>/<name>", "stringline.yaml",
                      "SL-MAN-008")
    return parse_pin(settings["estate"])


def refused(url):
    """Why sync fetches no url, or None. The reason never repeats the URL: it may hold a secret."""
    if not (isinstance(url, str) and url.startswith(tuple(f"{scheme}://" for scheme in SCHEMES))):
        return "url must start with https://, ssh:// or file://"
    if re.search(r"[\s\x00-\x1f\x7f-\x9f]", url):
        return "url must not contain whitespace or control characters"
    if "?" in url or "#" in url:
        return "url must not carry a query or fragment"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "url is not a valid URL"
    # Git decodes %3A and %40 in a user name, and reads https:///user:password@host as that host.
    if "%" in parts.netloc:
        return "url must not percent-encode its user name or host"
    if parts.scheme != "file" and not parts.hostname:
        return "url must name its host, e.g. https://github.com/acme/data-estate.git"
    if parts.password is not None or (parts.username is not None and parts.scheme != "ssh"):
        return "url must not carry a password, nor a user name outside ssh://; Git reads credentials from its helper"
    return None


def parse_pin(value):
    """The estate a pin names, as {repo | url, rev, path}; Invalid if this release reads no such pin.

    No message repeats the repository or URL, which may hold a secret.
    """
    def bad(message):
        return Invalid(message, "stringline.yaml", "SL-MAN-006")

    if isinstance(value, str):
        repo, at, rev = value.rpartition("@")
        value = {"repo": repo, "rev": rev} if at else {}
    if not (isinstance(value, dict) and len(value.keys() & {"repo", "url"}) == 1 and "rev" in value
            and value.keys() <= set(SOURCE)):
        raise bad("estate must be <owner>/<repo>@<commit SHA> or {repo | url, rev, path}")
    source = "repo" if "repo" in value else "url"
    name, rev, path = value[source], value["rev"], value.get("path", ".")
    if source == "repo" and not (isinstance(name, str) and REPO.fullmatch(name)):
        raise bad("repo must be a GitHub <owner>/<repo>, e.g. acme/data-estate")
    if source == "url" and refused(name):
        raise bad(refused(name))
    if not (isinstance(rev, str) and SHA.fullmatch(rev)):
        raise bad("rev must be a full commit SHA, 40 lowercase hex characters, never a branch or tag")
    # Checked as written: normalizing would read https://user@host as a directory.
    relative = PurePosixPath(path) if isinstance(path, str) and DIRECTORY.fullmatch(path) else None
    if relative is None or ".." in relative.parts:
        raise bad("path must be a relative directory in the repository, of letters, digits and . _ - /")
    return {source: name, "rev": rev, "path": str(relative)}


def describe(pin):
    """A pin as messages name it: <owner>/<repo>@<short SHA>, or estate@<short SHA> for a url, which may hold a
    secret, and the estate directory if it is not the root."""
    name = pin.get("repo") or ALIAS
    return f"{name}@{pin['rev'][:12]}" + ("" if pin["path"] == "." else f" ({shown(pin['path'], 'path')})")


def plain(value, what):
    grammar = PLAIN[what][0]
    return bool(reference(value)) if grammar is None else isinstance(value, str) and bool(grammar.fullmatch(value))


def shown(value, what="word"):
    """A value as check, sync and index print it: as written if it fits the grammar of what, else a placeholder."""
    return "null" if value is None else value if plain(value, what) else PLAIN[what][1]


def well_formed(entry):
    """Whether a lock entry has the shape this release writes; what the export leaves null may stay null."""
    def text(value, null=False):
        return isinstance(value, str) or (null and value is None)

    def kind(value, kinds):
        parts = reference(value)
        return bool(parts) and parts[0] in kinds

    def readable(key):
        try:
            return bool(MAJOR.fullmatch(key)) and int(key) > 0
        except ValueError:  # Python converts no integer of more than 4,300 digits.
            return False

    def major(key, value, parts):
        return (readable(key) and isinstance(value, dict) and value.keys() == MAJOR_FIELDS
                and all(text(value[field]) for field in MAJOR_FIELDS) and plain(value["file"], "file")
                and value["title"] == f"{parts[1]}.{parts[2]}"
                and kind(value["owner"], OWNER) and kind(value["producer"], ("component",))
                and value["status"] in ("draft", "active", "retired") and DIGEST.fullmatch(value["sha256"]))

    def fact(id_, value):
        parts = reference(id_)
        what = parts and parts[0]
        if not (what in FIELDS and isinstance(value, dict) and value.keys() == FIELDS[what]):
            return False
        if what == "event":
            majors = value["majors"]
            return isinstance(majors, dict) and bool(majors) and all(major(k, v, parts) for k, v in majors.items())
        # As the estate's check links them: an owner is a group or a user.
        if not (plain(value["file"], "file") and (value["owner"] is None or kind(value["owner"], OWNER))
                and text(value["status"], True)):
            return False
        columns = value.get("columns")
        return what == "component" or (
            text(value["version"], True) and text(value["sha256"]) and DIGEST.fullmatch(value["sha256"])
            and isinstance(value["address"], list) and all(map(text, value["address"])) and isinstance(columns, dict)
            and all(isinstance(c, dict) and c.keys() == COLUMN and text(c["name"])
                    and c["personalData"] in (*LABELS, UNASSESSED) for c in columns.values()))

    def row(value, definitions):
        return (isinstance(value, dict) and value.keys() == ROW and all(text(value[key]) for key in ("sink", "name"))
                and (value["implemented_by"] is None or kind(value["implemented_by"], ("component",)))
                and text(value["dataset"])
                and value["dataset"].startswith("dataset:") and value["dataset"] in definitions
                and isinstance(value["fields"], list)
                and all(isinstance(pair, list) and len(pair) == 2 and all(map(text, pair)) for pair in value["fields"]))

    if not isinstance(entry, dict):
        return False
    source = {key: entry[key] for key in SOURCE if key in entry}
    # A pin as stringline.yaml may write it, so a lock names no URL with a secret in it.
    try:
        if parse_pin(source) != source:
            return False
    except Invalid:
        return False
    return (entry.keys() - {"repo", "url"} == {"rev", "path", *FACTS}
            and all(isinstance(entry[key], str) for key in entry.keys() - {"definitions", "sinks"})
            and isinstance(entry["definitions"], dict) and isinstance(entry["sinks"], list)
            and all(fact(id_, value) for id_, value in entry["definitions"].items())
            and all(row(value, entry["definitions"]) for value in entry["sinks"]))


def parsed(text):
    """The entries of a lock in this release's format; Invalid says what is wrong with it."""
    def bad(message, code="SL-LOCK-001"):
        return Invalid(f"{message}; run `stringline sync`", str(LOCK), code)

    def unique(pairs):
        if any(count > 1 for count in Counter(key for key, _ in pairs).values()):
            raise bad("has a key twice in one object", "SL-LOCK-003")
        return dict(pairs)

    def constant(name):
        raise bad(f"{name} is not JSON")

    def number(literal):
        # json reads 1e400 as inf, which no lock holds and dumps() cannot write.
        if not math.isfinite(value := float(literal)):
            raise bad(f"{literal} is not a finite number")
        return value

    try:
        lock = json.loads(text, object_pairs_hook=unique, parse_constant=constant, parse_float=number)
        # How deep json reads, and writes again, differs by Python release; DEPTH is the same limit on each.
        level = [lock]
        for _ in range(DEPTH):
            level = [inner for value in level if isinstance(value, (dict, list))
                     for inner in (value.values() if isinstance(value, dict) else value)]
        if level:
            raise RecursionError
    except json.JSONDecodeError as error:
        raise bad(f"invalid JSON: {error}") from None
    except ValueError:  # Python converts no integer of more than 4,300 digits.
        raise bad("holds a number too long to read") from None
    except RecursionError:
        raise bad("nests too deeply to read") from None
    if not isinstance(lock, dict):
        raise bad("expected an object")
    if type(lock.get("format")) is int and 0 < lock["format"] < FORMAT:
        raise bad(f"was written in format {lock['format']} by an earlier release; sync rewrites it in format {FORMAT}",
                  "SL-LOCK-002")
    if type(lock.get("format")) is not int or lock["format"] != FORMAT:
        raise bad(f"has a format this release does not read (format {FORMAT})", "SL-LOCK-002")
    entries = lock.get("external")
    if lock.keys() != {"format", "external"} or not isinstance(entries, dict):
        raise bad("expected format and external, and nothing else")
    for alias, entry in entries.items():
        if not well_formed(entry):
            # A lock may hold anything: an alias is named only if it is the one sync writes.
            raise bad(f"external.{alias} is not an entry sync writes" if alias == ALIAS else
                      "external holds an entry under another alias than estate")
    return entries


def matching(entries, pins):
    """A diagnostic for each alias the lock lacks, holds unpinned, or holds at another source, path or commit."""
    found = []
    for alias in sorted(entries.keys() | pins.keys()):
        pin, entry = pins.get(alias), entries.get(alias)
        if pin is None:
            message = "holds an alias that stringline.yaml does not pin"
        elif entry is None:
            message = f"lacks {alias}, which stringline.yaml pins"
        elif any(entry.get(key) != pin.get(key) for key in SOURCE):
            was, now = describe(entry), describe(pin)
            message = (f"holds {alias} at {was}, but stringline.yaml pins {now}" if was != now else
                       f"holds {alias} from another source than stringline.yaml pins")
        else:
            continue
        found.append(Diagnostic("SL-LOCK-004", f"{message}; run `stringline sync`", str(LOCK)))
    return found


def lock_obstacle(root):
    """SL-LOCK-007 if a link or anything but a regular file stands at the lock, which is then never opened."""
    try:
        mode = os.lstat(root / LOCK).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return []
    if stat.S_ISLNK(mode):
        return [Diagnostic("SL-LOCK-007", LINKED, str(LOCK))]
    return [] if stat.S_ISREG(mode) else [Diagnostic("SL-LOCK-007", NOT_REGULAR, str(LOCK))]


def read_lock(root, pins):
    """The lock's entries if it matches pins, else None and the diagnostics that say why not."""
    found = lock_obstacle(root)
    if found:
        return None, found
    try:
        entries = parsed(read_file(root / LOCK).decode())
    except FileNotFoundError:
        return None, [Diagnostic("SL-LOCK-001", "no lock; run `stringline sync`", str(LOCK))]
    except (OSError, UnicodeError) as error:
        return None, [Diagnostic("SL-LOCK-001", f"{reason(error)}; run `stringline sync`", str(LOCK))]
    except Invalid as error:
        return None, [Diagnostic(error.code, str(error), str(LOCK))]
    found = matching(entries, pins)
    return (None if found else entries), found


def listed(settings):
    """What stringline.yaml lists under uses, [] without uses, or None and a diagnostic at each entry it cannot read.

    No message repeats an entry: a finding points at it.
    """
    if "uses" not in settings:
        return [], []
    uses = settings["uses"]

    def bad(message, at):
        return Diagnostic("SL-MAN-009", message, "stringline.yaml", at)

    if not (isinstance(uses, list) and uses):
        return None, [bad("uses must be a non-empty list of {event, major} and {dataset, columns} entries", "uses")]
    found, seen = [], set()
    for i, use in enumerate(uses):
        at = f"uses[{i}]"
        if not (isinstance(use, dict) and use.keys() in ({"event", "major"}, {"dataset"}, {"dataset", "columns"})):
            found.append(bad("expected event and major, or dataset and optionally columns, and no other key", at))
            continue
        kind = "event" if "event" in use else "dataset"
        parts = reference(use[kind])
        columns = use.get("columns")
        if not (parts and parts[0] == kind and len(parts[2]) <= 63):
            found.append(bad(f"{kind} must be {'an event' if kind == 'event' else 'a dataset'} ID, e.g. "
                             f"{kind}:<namespace>/<name>", at))
        elif kind == "event" and not (type(use["major"]) is int and use["major"] >= 1):
            found.append(bad("major must be a positive integer, e.g. major: 1", at))
        elif "columns" in use and not (isinstance(columns, list) and columns
                                       and all(isinstance(c, str) and c for c in columns)
                                       and len(set(columns)) == len(columns)):
            found.append(bad("columns must be a non-empty list of distinct column names", at))
        elif (key := (use[kind], use.get("major"))) in seen:
            found.append(bad(f"repeats {use['event']} v{use['major']}" if kind == "event" else
                             f"lists {use['dataset']} twice", at))
        else:
            seen.add(key)
    return (None if found else uses), found


def linked(settings):
    """The pin of each alias and the uses stringline.yaml names, and a diagnostic for each part this release cannot
    read; pins is None if it names no pin this release reads."""
    try:
        pins, found = {ALIAS: pinned(settings)}, []
    except Invalid as error:
        pins, found = None, [Diagnostic(error.code, str(error), error.file)]
    uses, problems = listed(settings)
    return pins, uses, found + problems


def remote_identity(url):
    """Compare Git transports by repository without using or printing credentials."""
    if url.startswith("/"):
        return "file", Path(url).resolve()
    if "://" not in url:
        scp = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", url)
        if not scp:
            return None
        url = f"ssh://{scp[1]}/{scp[2]}"
    parts = urlsplit(url)
    if parts.scheme == "file" and parts.hostname in (None, "localhost") and parts.path.startswith("/"):
        return "file", Path(unquote(parts.path)).resolve()
    if parts.scheme not in ("https", "http", "ssh") or not parts.hostname or parts.path in ("", "/"):
        return None
    path = parts.path.strip("/")
    port = parts.port
    if port == {"https": 443, "http": 80, "ssh": 22}[parts.scheme]:
        port = None
    if parts.hostname == "github.com":
        path = path.lower()
    path = path.removesuffix(".git")
    if port is None and parts.scheme in ("https", "ssh"):
        return parts.hostname, path
    return parts.scheme, parts.hostname, port, path


def pin_warnings(here, settings):
    """Detect a same-repo pin when local Git metadata is available, without fetching or reading commits."""
    here = here.resolve()
    if not any((path / ".git").exists() for path in (here, *here.parents)):
        return []
    try:
        pin = parse_pin(settings["estate"])
        url = pin["url"] if "url" in pin else f"https://github.com/{pin['repo']}.git"
        identity = remote_identity(url)
        if identity is None:
            return []
        same = False
        if identity[0] == "file":
            for flag in ("--show-toplevel", "--git-common-dir"):
                directory = git(here, "rev-parse", "--path-format=absolute", flag, cwd=here).rstrip(b"\n")
                if Path(os.fsdecode(directory)).resolve() == identity[1]:
                    same = True
                    break
        if not same:
            origin = git(here, "config", "--local", "--get", "remote.origin.url", cwd=here).decode().strip()
            same = identity == remote_identity(origin)
    except (Invalid, OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
        return []
    return [Diagnostic("SL-LINK-003", "pins this repository; use `stringline export` in the estate to test against "
                       "working-tree schemas", "stringline.yaml", "estate", "warning")] if same else []


def used(use):
    return use.get("event") or use["dataset"]


def event_file(id_, major):
    """Where sync writes the schema of an event major: from a validated ID and major, never from a lock value."""
    _, namespace, name = reference(id_)
    return EVENTS / namespace / f"{name}.v{major}.schema.json"


def contract_file(id_):
    _, namespace, name = reference(id_)
    return CONTRACTS / namespace / f"{name}.odcs.yaml"


def used_files(uses):
    return {(event_file(use["event"], use["major"]) if "event" in use else contract_file(use["dataset"])): use
            for use in uses}


def below(root):
    """Every path below root that is not a directory, without following a link; [] without root.

    Callers run obstacles() first, which refuses a link or an unreadable directory here.
    """
    try:
        with os.scandir(root) as listing:
            items = sorted(listing, key=lambda item: item.name)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [path for item in items
            for path in (below(Path(item.path)) if item.is_dir(follow_symlinks=False) else [Path(item.path)])]


def extras(files, root):
    return [path.relative_to(root) for tree in MANAGED for path in below(root / tree)
            if path.relative_to(root) not in files]


def obstacles(files, root, *, export=False):
    """Find links, wrong entry types, unreadable directories and case variants of generated file names.

    Inspect the lock and managed trees for sync and linked check, or only the trees at the export destination.
    Check each directory before reading below it, so nothing below a link is reached.
    """
    command = "export" if export else "sync"
    if export and not os.path.lexists(root):
        return []
    found = lock_obstacle(root) if not export else []
    directories = {path.parent for path in files}
    # Expected names by their case-folded spelling; a name sync writes is compared exactly.
    spelled = {str(path).casefold(): path for path in {FILES, *MANAGED, *directories, *files}}
    if not export:
        spelled[str(LOCK).casefold()] = LOCK

    def report(code, message, path):
        location = "." if export and path == Path(".") else shown(str(path), "path")
        found.append(Diagnostic(code, message, location))

    def named(path):
        """Whether path, as its directory lists it, is spelled as any path sync writes there; else it is reported."""
        expected = spelled.get(str(path).casefold())
        if expected is None or expected == path:
            return True
        report("SL-LOCK-008", f"differs only in case from {expected}, which {command} writes; rename it to {expected.name}"
               f" and run `stringline {command}`", path)
        return False

    def listing(directory):
        """The entries of directory by name, each spelled as sync writes it; a case variant or a directory that
        cannot be listed is reported."""
        try:
            with os.scandir(root / directory) as entries:
                return {e.name: e for e in sorted(entries, key=lambda e: e.name) if named(directory / e.name)}
        except OSError as error:
            report("SL-LOCK-007", f"cannot be listed: {reason(error)}; fix it and run `stringline {command}`", directory)
            return {}

    def directory(path, entries):
        """Whether path is a directory sync may read below; a link or another entry there is reported."""
        entry = entries.get(path.name)
        if entry is not None and entry.is_symlink():
            report("SL-LOCK-007", LINKED.replace("sync", command), path)
        elif entry is not None and not entry.is_dir(follow_symlinks=False):
            report("SL-LOCK-007", f"is not a directory; move it away and run `stringline {command}`", path)
        return entry is not None and not entry.is_symlink() and entry.is_dir(follow_symlinks=False)

    def walk(directory):
        for name, entry in listing(directory).items():
            path = directory / name
            if entry.is_symlink():
                report("SL-LOCK-007", LINKED.replace("sync", command), path)
            elif entry.is_dir(follow_symlinks=False):
                if path in files:
                    report("SL-LOCK-007", NOT_REGULAR.replace("sync", command), path)
                else:
                    walk(path)
            elif path in directories:
                report("SL-LOCK-007", f"is not a directory; move it away and run `stringline {command}`", path)
            elif not entry.is_file(follow_symlinks=False):
                report("SL-LOCK-007", NOT_REGULAR.replace("sync", command), path)

    # Listing the repository root also reports a case variant of the lock or of stringline/.
    if directory(FILES, listing(Path("."))):
        entries = listing(FILES)
        for tree in MANAGED:
            if directory(tree, entries):
                walk(tree)
    return found


def holds(entry, settings, uses):
    """A diagnostic for each difference between the IDs and event majors of a lock entry and those stringline.yaml
    names; the order of uses and their columns never enter the lock."""
    component = settings.get("component")
    named = {*([component] if component is not None else []), *map(used, uses)}
    majors = {(use["event"], use["major"]) for use in uses if "event" in use}
    definitions = entry["definitions"]
    locked = {(id_, int(major)) for id_, fact in definitions.items() for major in fact.get("majors", {})}
    found = [f"lacks {id_}, which stringline.yaml names" for id_ in sorted(named - definitions.keys())]
    found += [f"holds {id_}, which stringline.yaml does not name" for id_ in sorted(definitions.keys() - named)]
    found += [f"lacks {id_} v{major}, which stringline.yaml uses" for id_, major in sorted(majors - locked)
              if id_ in definitions]
    found += [f"holds {id_} v{major}, which stringline.yaml does not use" for id_, major in sorted(locked - majors)
              if id_ in named]
    return [Diagnostic("SL-LOCK-005", f"{message}; run `stringline sync`", str(LOCK)) for message in found]


def index(root, settings):
    """The locked IDs of a linked repository, each with the alias of its estate, and the diagnostics."""
    pins, uses, found = linked(settings)
    if not found:
        entries, found = read_lock(root, pins)
    if not found:
        found = [d for entry in entries.values() for d in holds(entry, settings, uses)]
    if found:
        return found, {}
    referenced = defaultdict(list)
    for i, use in enumerate(uses):
        referenced[used(use)].append(f"stringline.yaml:uses[{i}]")

    def sources(fact):
        """An event's file per major, in numeric order, or the one file of another ID."""
        if "majors" in fact:
            return [fact["majors"][key]["file"] for key in sorted(fact["majors"], key=int)]
        return [fact["file"]]

    return [], {shown(id_, "id"): {"definitions": [shown(file, "file") for file in sources(fact)],
                                   "referenced_by": referenced[id_], "estate": alias}
                for alias, entry in sorted(entries.items()) for id_, fact in sorted(entry["definitions"].items())}


def check(root, settings):
    """Check a linked repository offline, from stringline.yaml, the lock and the synced files alone.

    Returns the diagnostics, the exit status (2: could not check, 1: failed, 0: passed) and the line a pass prints.
    """
    pins, uses, found = linked(settings)
    if not found and "uses" not in settings:
        found = [Diagnostic("SL-LINK-001", "lists nothing under uses, so check has nothing to check; list what "
                            "this repository's code produces or consumes", "stringline.yaml")]
    files = used_files(uses or [])
    if not found:
        found = obstacles(files, root)
    if not found:
        entries, found = read_lock(root, pins)
    if not found:
        entry, pin = entries[ALIAS], pins[ALIAS]
        found = holds(entry, settings, uses)
    if found:
        return found, 2, None
    for path, use in files.items():
        fact = entry["definitions"][used(use)]
        digest = (fact["majors"][str(use["major"])] if "event" in use else fact)["sha256"]
        try:
            data = read_file(root / path)
        except FileNotFoundError:
            found.append(Diagnostic("SL-LOCK-006", "is missing; run `stringline sync`", str(path)))
            continue
        except OSError as error:
            found.append(Diagnostic("SL-LOCK-006", f"cannot be read: {reason(error)}; run `stringline sync`", str(path)))
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            found.append(Diagnostic("SL-LOCK-006", f"differs from its sha256 in {LOCK}; run `stringline sync`",
                                    str(path)))
    found += [Diagnostic("SL-LOCK-006", f"is not in {LOCK}; run `stringline sync`, which removes it",
                         shown(str(path), "file"))
              for path in extras(files, root)]
    structural = bool(found)
    for i, use in enumerate(uses):
        at, id_ = f"uses[{i}]", used(use)
        fact, what = entry["definitions"][id_], id_
        if "event" in use:
            fact, what = fact["majors"][str(use["major"])], f"{id_} v{use['major']}"
        if fact["status"] == "retired":
            found.append(Diagnostic("SL-USE-002", f"{what} is retired at {describe(pin)}", "stringline.yaml", at))
        elif fact["status"] == "deprecated":
            found.append(Diagnostic("SL-USE-003", f"{what} is deprecated at {describe(pin)}", "stringline.yaml", at,
                                    "warning"))
        elif "event" in use and fact["status"] == "draft":
            found.append(Diagnostic("SL-USE-004", f"{what} is a draft at {describe(pin)}; it may change or be removed "
                                    "without a new major", "stringline.yaml", at, "warning"))
        for j, column in enumerate(use.get("columns", [])):
            # By match name, then by name; the dataset may have more columns.
            if column not in fact["columns"] and all(c["name"] != column for c in fact["columns"].values()):
                found.append(Diagnostic("SL-USE-001", f"{id_} has no such column at {describe(pin)}",
                                        "stringline.yaml", f"{at}.columns[{j}]"))
    status = 2 if structural else int(any(d.severity == "error" for d in found))
    return found, status, f"check: {len(uses)} uses resolve at {describe(pin)}; code is not compared with the estate"


def git(repo, *args, cwd, data=None):
    """Run Git in repo with the transports sync allows and no prompt; return its output as bytes."""
    environ = {key: value for key, value in os.environ.items() if key not in REPOSITORY}
    environ |= {"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:ssh:file"}
    return subprocess.run(["git", "-C", str(repo), *args], cwd=cwd, input=data, capture_output=True, check=True,
                          env=environ).stdout


def extract(repo, pin, tree, root):
    """Write the files of the estate directory at the pinned commit under tree, from Git objects alone.

    Invalid at a symlink or a submodule in the estate directory or above it, or a path that would leave it. For an
    estate in a subdirectory, the repository's plain CODEOWNERS and Stringline workflow files come too.
    """
    path, files = pin["path"], []
    for record in git(repo, "ls-tree", "-r", "-z", "--full-tree", pin["rev"], cwd=root).split(b"\0")[:-1]:
        meta, name = record.split(b"\t", 1)
        mode, kind, sha = meta.decode().split()
        name = os.fsdecode(name)
        inside = path == "." or name.startswith(f"{path}/")
        if mode == "120000" and (inside or name == path or path.startswith(f"{name}/")):
            raise Invalid(f"{shown(name, 'path')} is a symlink; sync follows no links", code="SL-SYNC-002")
        if not inside:
            if name in (*OWNER_FILES, WORKFLOW) and mode in ("100644", "100755"):
                files.append((name, sha))
            continue
        if kind != "blob":
            raise Invalid(f"{shown(name, 'path')} is a submodule; sync reads the estate's own files only",
                          code="SL-SYNC-002")
        if any(part in ("", ".", "..", ".git") for part in name.split("/")):
            raise Invalid(f"{shown(name, 'path')} is a path outside the estate", code="SL-SYNC-002")
        files.append((name, sha))
    out = git(repo, "cat-file", "--batch", cwd=root, data="".join(f"{sha}\n" for _, sha in files).encode()) if files else b""
    at = 0
    for name, _ in files:
        end = out.index(b"\n", at)
        size = int(out[at:end].split()[2])
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # "x" refuses two paths that one case-insensitive file system takes for the same file.
        with target.open("xb") as file:
            file.write(out[end + 1:end + 1 + size])
        at = end + 2 + size


def confined(estate, boundary):
    """Read an estate-relative name only within the given boundary."""

    def read(path):
        source = Path(os.path.realpath(estate.root / path))
        if not source.is_relative_to(boundary):
            raise Invalid(f"{path} resolves outside the estate; sync reads nothing there", str(path), "SL-SYNC-002")
        return source.read_text()

    return read


def contract_reader(estate, contracts, read=None, selected=None):
    """Keep the original bytes of the contracts being exported, from the same read that checks them."""
    if read is None:
        read = estate.read

    def capture(path):
        if not path.match("contracts/*/*.odcs.yaml") or (selected is not None and path not in selected):
            return read(path)
        source = Path(os.path.realpath(estate.root / path))
        if not source.is_relative_to(estate.root):
            raise Invalid("resolves outside the estate", str(path), "SL-READ-004")
        data = read_file(source)
        text = data.decode()
        contracts[path] = data
        return text

    return capture


def derive(root, alias, pin, settings, uses, clone=None):
    """The scoped lock entry for pin, its files and diagnostics.

    It fetches the commit over https, ssh or file, or reads it from a local clone's objects, and checks the estate
    there in this process, without history, as `stringline check` would; it runs no code of the estate.
    """
    source = str(clone) if clone else f"https://github.com/{pin['repo']}.git" if "repo" in pin else pin["url"]
    # Only a source Stringline built is printed: a pinned url was refused if it carried credentials, and a clone is
    # whatever was typed after --from.
    origin = " from its --from clone" if clone else "" if source == pin.get("url") else f" from {source}"

    def problem(code, message):
        return None, {}, [Diagnostic(code, f"{alias}: {message}", "stringline.yaml")]

    with tempfile.TemporaryDirectory(prefix="stringline-sync-") as scratch:
        repo, tree = Path(scratch, "repo.git"), Path(scratch, "tree")
        try:
            git(scratch, "init", "-q", "--bare", str(repo), cwd=root)
            # A scratch clone never needs background maintenance, which races TemporaryDirectory cleanup on fast exits.
            git(repo, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "--no-tags", "--depth", "1",
                source, pin["rev"], cwd=root)
        except subprocess.CalledProcessError as error:
            return problem("SL-SYNC-001", f"cannot fetch {describe(pin)}{origin}: {git_failure(error)}")
        try:
            # The SHA of an annotated tag fetches too, and show would read the tag's header as the commit date.
            kind = git(repo, "cat-file", "-t", pin["rev"], cwd=root).decode().strip()
            if kind != "commit":
                return problem("SL-SYNC-001", f"{describe(pin)} names a {kind}, not a commit")
            committed = git(repo, "show", "-s", "--format=%cI", pin["rev"], cwd=root).decode().strip()
            extract(repo, pin, tree, root)
        except subprocess.CalledProcessError as error:
            return problem("SL-SYNC-001", f"cannot read {describe(pin)}: {git_failure(error)}")
        except Invalid as error:
            return problem(error.code, f"{describe(pin)}: {error}")
        except OSError as error:
            return problem("SL-SYNC-002", f"{describe(pin)}: cannot write its files: {reason(error)}")
        estate = Estate((tree / pin["path"]).resolve())
        if not estate.root.is_dir():
            return problem("SL-SYNC-003", f"{describe(pin)} has no directory {shown(pin['path'], 'path')}")
        # Declarations read the estate; the ownership check also sees the owner file and workflow above it.
        contracts = {}
        selected = {contract_file(use["dataset"]).relative_to(FILES) for use in uses if "dataset" in use}
        read = confined(estate, estate.root)
        found, _, _, export = check_estate(estate, None, read=contract_reader(estate, contracts, read, selected),
                                           any_release=True, prefix="" if pin["path"] == "." else f"{pin['path']}/",
                                           read_owners=confined(estate, tree.resolve()))
        errors = [d for d in found if d.severity == "error"]
        if not errors:
            entry = json.loads(dumps(pin | {"committed": committed} | export))
            entry, written, problems = scope(estate.root, settings, uses, pin, entry, contracts, read)
    up = "../" * len(Path(pin["path"]).parts)
    controls = {*CONTROL_FILES, *OWNER_FILES, *(f"{up}{name}" for name in (*OWNER_FILES, WORKFLOW))}

    def location(d):
        if not d.file:
            return ""
        name = d.file if d.code == "SL-OWN-004" and d.file in controls else shown(d.file, "file")
        return f" in {name}"

    # Forward the finding's code and location without echoing the pinned estate's diagnostic text.
    warnings = list(dict.fromkeys(
        Diagnostic(d.code, f"{alias}: {describe(pin)}: declared owner is not among the code owners{location(d)}",
                   "stringline.yaml", severity="warning")
        for d in found if d.code == "SL-OWN-005"))
    if errors:
        return None, {}, warnings + [
            Diagnostic("SL-SYNC-003", f"{alias}: {describe(pin)} does not check clean, so it has no export: "
                       f"{d.code}{location(d)}" +
                       ("; label it none, indirect or direct in the estate, then pin that commit and sync"
                        if d.code in ("SL-CON-005", "SL-EVT-015") else ""),
                       "stringline.yaml")
            for d in errors]
    return entry, written, warnings + problems


def schema_file(schema):
    """The bytes sync and export write for an event major: its resolved schema, cleaned, in the export's JSON form."""
    output = cleaned(schema)
    # Why it has none would repeat the value, such as a set or bytes that hold a URL.
    if unwritable(output):
        raise Invalid("has no JSON form", code="SL-EVT-002")
    if output.get("$schema", DIALECT) not in (DIALECT, f"{DIALECT}#"):
        raise Invalid(f"declares a $schema other than {DIALECT}", code="SL-EVT-002")
    return dumps(output).encode()


def scope(root, settings, uses, pin, entry, contracts, read):
    """What sync locks of an export and the files it writes, or the diagnostics that say why it locks nothing.

    It keeps component, each used ID, a dataset whole, and the enabled sink mappings that read a used dataset.
    """
    definitions, kept, files, found = entry["definitions"], {}, {}, []

    def missing(what, at):
        found.append(Diagnostic("SL-LINK-002", f"{what} is not defined by the estate at {describe(pin)}",
                                "stringline.yaml", at))

    component = settings.get("component")
    if component is not None and component not in definitions:
        missing(f"component {component}", "component")
    elif component is not None:
        kept[component] = definitions[component]
    for i, use in enumerate(uses):
        at, id_ = f"uses[{i}]", used(use)
        if "dataset" in use:
            fact = definitions.get(id_)
            if fact is None:
                missing(id_, at)
            elif (data := contracts.get(Path(fact["file"]))) is None:
                missing(f"ODCS contract for {id_}", at)
            else:
                kept[id_] = fact | {"sha256": hashlib.sha256(data).hexdigest()}
                files[contract_file(id_)] = data
            continue
        key = str(use["major"])
        fact = definitions.get(id_, {}).get("majors", {}).get(key)
        if fact is None:
            missing(f"{id_} v{key}", at)
            continue
        try:
            data = schema_file(resolved(Path(fact["file"]), read, root))
        except Invalid as error:
            found.append(Diagnostic("SL-SYNC-005", f"{id_} v{key}: {shown(fact['file'], 'file')} {error}",
                                    "stringline.yaml", at))
            continue
        kept.setdefault(id_, {"majors": {}})["majors"][key] = fact | {"sha256": hashlib.sha256(data).hexdigest()}
        files[event_file(id_, use["major"])] = data
    sinks = [row for row in entry["sinks"] if row["dataset"] in kept]
    return entry | {"definitions": kept, "sinks": sinks}, files, found


def changes(old, new):
    """What a linked repository sees change from lock entry old to new, compared as JSON: true is no 1. Each value is
    printed through shown()."""
    lines = []
    before, after = old["definitions"], new["definitions"]
    lines += [f"added {shown(id_, 'id')}" for id_ in sorted(after.keys() - before.keys())]
    lines += [f"removed {shown(id_, 'id')}" for id_ in sorted(before.keys() - after.keys())]
    for id_ in sorted(before.keys() & after.keys()):
        name = shown(id_, "id")
        for field in ("status", "version"):
            previous, current = before[id_].get(field), after[id_].get(field)
            if previous != current:
                grammar = "version" if field == "version" else "word"
                lines.append(f"{name}: {field} {shown(previous, grammar)} -> {shown(current, grammar)}")
        was, now = before[id_].get("columns", {}), after[id_].get("columns", {})
        for column in sorted(was.keys() | now.keys()):
            if dumps(was.get(column)) != dumps(now.get(column)):
                lines.append(f"{name}: column {shown(column)} " +
                             ("added" if column not in was else "removed" if column not in now else "changed"))
        # Only a uses edit adds or removes a major of a locked event.
        was, now = before[id_].get("majors", {}), after[id_].get("majors", {})
        for key in sorted(was.keys() | now.keys(), key=int):
            if key not in was or key not in now:
                lines.append(f"{name}: major {shown(key)} {'added' if key not in was else 'removed'}")
                continue
            if was[key]["status"] != now[key]["status"]:
                lines.append(f"{name} v{shown(key)}: status {shown(was[key]['status'])} -> {shown(now[key]['status'])}")
            if was[key]["sha256"] != now[key]["sha256"]:
                lines.append(f"{name} v{shown(key)}: schema changed")

    def located(definitions):
        return {address: id_ for id_, fact in definitions.items() for address in fact.get("address", [])}

    was, now = located(before), located(after)
    for address in sorted(was.keys() & now.keys()):
        if was[address] != now[address]:
            lines.append(f"{shown(address, 'address')} now resolves to {shown(now[address], 'id')} "
                         f"(owner {shown(after[now[address]].get('owner'), 'id')}), was {shown(was[address], 'id')} "
                         f"(owner {shown(before[was[address]].get('owner'), 'id')})")

    def mappings(entry):
        return {(row["sink"], row["name"], row["dataset"]): row for row in entry["sinks"]}

    was, now = mappings(old), mappings(new)
    for key in sorted(was.keys() | now.keys()):
        if dumps(was.get(key)) != dumps(now.get(key)):
            lines.append(f"sink mapping {shown(key[0])}/{shown(key[1])} ({shown(key[2], 'id')}) " +
                         ("added" if key not in was else "removed" if key not in now else "changed"))
    return lines


def replace(path, data):
    """Write the bytes data to path in one step; a failure leaves the old file as it was."""
    descriptor, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        os.chmod(scratch, 0o644)
        os.replace(scratch, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(scratch)
        raise


def read_file(path):
    """The bytes of the regular file at path; OSError if a link stands there or anything but a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return file.read()


def contents(path):
    """The bytes of the file at path, or None if there is none or it cannot be read."""
    try:
        return read_file(path)
    except OSError:
        return None


def guarded(path, *, root, make=False, command="sync"):
    """Check with lstat, right before sync writes or removes path, that each directory above it is a directory and no
    link, making a missing one if make; Invalid (SL-LOCK-007) names the first that is not."""
    at = Path()
    for part in path.parent.parts:
        at /= part
        directory = root / at
        if make and not os.path.lexists(directory):
            os.mkdir(directory)
        mode = os.lstat(directory).st_mode
        if stat.S_ISLNK(mode):
            raise Invalid(LINKED.replace("sync", command), shown(str(at), "path"), "SL-LOCK-007")
        if not stat.S_ISDIR(mode):
            raise Invalid(f"is not a directory; move it away and run `stringline {command}`", shown(str(at), "path"),
                          "SL-LOCK-007")


def export_files(estate, exported, contracts, destination, typed, check_only):
    """Compare or publish the working estate's schemas and contracts."""
    try:
        # Resolve the closest existing ancestor strictly. In particular a dangling link is an
        # obstacle, even though its target could be created by an ordinary mkdir with parents.
        existing = next(p for p in (destination, *destination.parents) if os.path.lexists(p))
        ancestor = existing.resolve(strict=True)
        root = Path(os.path.normpath(ancestor / destination.relative_to(existing)))
        if not ancestor.is_dir():
            return [Diagnostic("SL-LOCK-007", "is not a directory", str(typed))]
    except (OSError, RuntimeError) as error:
        message = reason(error) if isinstance(error, OSError) else "symbolic link loop"
        return [Diagnostic("SL-LOCK-007", f"cannot resolve destination: {message}", str(typed))]

    files, found = {}, []
    for id_, definition in exported["definitions"].items():
        if id_.startswith("dataset:") and (data := contracts.get(Path(definition["file"]))) is not None:
            files[contract_file(id_)] = data
        for major, fact in definition.get("majors", {}).items():
            path = Path(fact["file"])
            try:
                files[event_file(id_, major)] = schema_file(resolved(path, estate.read, estate.root))
            except Invalid as error:
                found.append(Diagnostic(error.code, str(error), error.file or str(path), error.path))
    if found:
        return found

    if problems := obstacles(files, root, export=True):
        return [Diagnostic(problem.code, problem.message, str(typed / problem.file))
                for problem in problems]
    try:
        extra = extras(files, root)
    except OSError as error:
        return [Diagnostic("SL-LOCK-007", f"cannot be listed: {reason(error)}", str(typed / FILES))]
    if check_only:
        for path, data in files.items():
            try:
                current = read_file(root / path)
            except FileNotFoundError:
                found.append(Diagnostic("SL-EXP-001", "is missing", str(typed / path)))
            except OSError as error:
                found.append(Diagnostic("SL-LOCK-007", f"cannot be read: {reason(error)}", str(typed / path)))
            else:
                if current != data:
                    found.append(Diagnostic("SL-EXP-001", "differs from what export writes", str(typed / path)))
        return found + [
            Diagnostic("SL-EXP-001", "export removes this file", str(typed / shown(str(path), "file")))
            for path in extra
        ]
    changed = {path: data for path, data in files.items() if contents(root / path) != data}
    return publish_export(root, typed, changed, extra) if changed or extra else []


def check_removable_flags(tree):
    """A published backup must be removable, including files whose staged placeholders are removable."""
    if not hasattr(os.stat_result, "st_flags"):
        return
    flags = sum(getattr(stat, name, 0) for name in (
        "UF_IMMUTABLE", "SF_IMMUTABLE", "UF_APPEND", "SF_APPEND", "UF_NOUNLINK", "SF_NOUNLINK"))

    def failed(error):
        raise error

    for directory, _, filenames in tree.walk(on_error=failed):
        for path in (directory, *(directory / name for name in filenames)):
            if path.lstat().st_flags & flags:
                raise Invalid("cannot be removed: file flags prevent removal", str(path), "SL-LOCK-007")


def publish_export(root, typed, changed, extra):
    """Stage both managed trees before publishing, rolling back earlier renames on failure."""
    extra = set(extra)
    paths = changed.keys() | extra
    targets = {}
    for tree in MANAGED:
        selected = {path for path in paths if path.is_relative_to(tree)}
        if not selected:
            continue
        target = root / tree
        while not os.path.lexists(target.parent):
            target = target.parent
        # Both trees can sit below the same missing parent; publish that branch with one rename.
        targets.setdefault(target, set()).update(selected)
    at, action = next(iter(targets)), "written"
    scratch, keep_backup = None, False
    found = []
    prepared, displaced, published = {}, set(), set()

    def copy_schema(source, destination):
        path = Path(source).relative_to(root)
        if path in extra:
            # Only the directory permissions matter for unlinking. An obsolete file may be unreadable.
            Path(destination).touch()
        elif path not in changed:
            shutil.copy2(source, destination, follow_symlinks=False)

    try:
        guarded(at, root=root, command="export")
        scratch = Path(tempfile.mkdtemp(prefix=".stringline-export-", dir=at.parent))
        for i, (target, selected) in enumerate(targets.items()):
            at, action = target, "written"
            guarded(target, root=root, command="export")
            previous = target.lstat() if os.path.lexists(target) else None
            if previous is not None and (target not in (root / EVENTS, root / CONTRACTS) or not stat.S_ISDIR(previous.st_mode)):
                raise Invalid("destination changed during export", code="SL-LOCK-007")
            slot = scratch / str(i)
            slot.mkdir()
            stage, backup = slot / "next", slot / "previous"
            if previous is not None:
                check_removable_flags(target)
                shutil.copytree(target, stage, symlinks=True, copy_function=copy_schema)
            else:
                stage.mkdir(mode=0o777)
            for path in sorted(selected & changed.keys()):
                at = root / path
                staged = stage / at.relative_to(target)
                guarded(staged, root=root, make=True, command="export")
                replace(staged, changed[path])
            action = "removed"
            for path in sorted(selected & extra):
                at = root / path
                staged = stage / at.relative_to(target)
                guarded(staged, root=root, command="export")
                staged.unlink()
            # A link added to the old tree after preflight may have been copied to staging.
            for staged in below(stage):
                at = target / staged.relative_to(stage)
                if not stat.S_ISREG(staged.lstat().st_mode):
                    raise Invalid("destination changed during export", code="SL-LOCK-007")
            prepared[target] = stage, backup, previous

        try:
            for target, (stage, backup, previous) in prepared.items():
                at, action = target, "published"
                guarded(target, root=root, command="export")
                current = target.lstat() if os.path.lexists(target) else None
                # Listing the old tree can update atime. An inode change or directory modification
                # means another writer touched the destination while this export was staging.
                if previous is None and current is not None or previous is not None and (
                    current is None or (current.st_dev, current.st_ino, current.st_mtime_ns) !=
                    (previous.st_dev, previous.st_ino, previous.st_mtime_ns)
                ):
                    raise Invalid("destination changed during export", code="SL-LOCK-007")
                if previous is not None:
                    check_removable_flags(target)
                    os.rename(target, backup)
                    displaced.add(target)
                os.rename(stage, target)
                published.add(target)
        except BaseException:
            for target in reversed(prepared):
                stage, backup, _ = prepared[target]
                try:
                    if target in published:
                        os.rename(target, stage)
                    if target in displaced:
                        os.rename(backup, target)
                except OSError as error:
                    keep_backup = True
                    location = typed / target.relative_to(root) if target.is_relative_to(root) else typed
                    recovery = (f"previous tree is saved at {backup}" if target in displaced else
                                f"new tree remains in place; staging is saved at {scratch}")
                    found.append(Diagnostic("SL-LOCK-007", f"cannot restore the previous export: {reason(error)}; "
                                            f"{recovery}", str(location)))
            raise
    except (OSError, Invalid) as error:
        affected = Path(error.file) if isinstance(error, Invalid) and error.file else at
        if not affected.is_relative_to(root):
            affected = at
        relative = affected.relative_to(root) if affected.is_relative_to(root) else Path()
        location = typed / shown(str(relative), "path") if relative != Path() else typed
        message = str(error) if isinstance(error, Invalid) else f"cannot be {action}: {reason(error)}"
        found.append(Diagnostic("SL-LOCK-007", message, str(location)))
    finally:
        if scratch is not None and not keep_backup:
            # Only directories need write permission for cleanup. A file in the old tree can
            # have another hard link outside the managed subtree.
            for directory, _, _ in scratch.walk():
                with contextlib.suppress(OSError):
                    directory.chmod(0o700)
            try:
                shutil.rmtree(scratch)
            except OSError as error:
                found.append(Diagnostic("SL-LOCK-007", f"cannot clean up staging directory {scratch}: {reason(error)}",
                                        str(typed)))
    return found


def sync(root, settings, check_only=False, clones=None):
    """Write stringline.lock.json and the files for what stringline.yaml pins and uses, or with check_only fail
    unless that writes nothing.

    clones maps an alias to a local clone to read its commit from. Returns the diagnostics and the lines to print.
    Every check runs before the first write, preflight again after the fetch, and each write and removal refuses a
    link above it; files are replaced first, extras removed, and the lock replaced last.
    """
    clones = clones or {}
    pins, uses, found = linked(settings)
    if found:
        return found, []
    unknown = sorted(clones.keys() - pins.keys())
    if unknown:
        raise InputError(f"sync: --from names {', '.join(unknown)}; stringline.yaml pins {', '.join(pins)}")
    found = obstacles(used_files(uses), root)
    if found:
        return found, []
    if check_only:
        locked, found = read_lock(root, pins)
        if found:
            return found, []
    else:
        try:
            locked = parsed(read_file(root / LOCK).decode())
        except (OSError, UnicodeError, Invalid):
            locked = {}
    staged, files, lines = {}, {}, []
    for alias, pin in pins.items():
        entry, written, problems = derive(root, alias, pin, settings, uses, clones.get(alias))
        files |= written
        found += problems
        staged[alias] = entry
    if any(d.severity == "error" for d in found):
        return found, []
    for alias, entry in staged.items():
        old = locked.get(alias)
        # As JSON reads them: true is no 1.
        if old is not None and dumps(old) == dumps(entry):
            lines.append(f"sync: {alias}: {describe(entry)}, unchanged")
            continue
        if check_only:
            found.append(Diagnostic("SL-SYNC-004", f"differs from {alias} at {describe(entry)}; run `stringline sync`",
                                    str(LOCK)))
        header = f"sync: {alias}: {describe(entry)}"
        if old is None:
            header += f", definitions: {len(entry['definitions'])}, sink mappings: {len(entry['sinks'])}"
        elif any(old.get(key) != entry.get(key) for key in SOURCE):
            header += f", was {describe(old)}" if describe(old) != describe(entry) else ", was another source"
        lines.append(header)
        lines += [f"  {line}" for line in changes(old, entry)] if old else []
    # Fetching takes a while: a link or special file put in place meanwhile is refused as one that stood before.
    problems = obstacles(files, root)
    if problems:
        return found + problems, []
    text = dumps({"format": FORMAT, "external": staged}).encode()
    # Files are compared even where the lock is as sync writes it.
    changed = {path: data for path, data in files.items() if contents(root / path) != data}
    extra = extras(files, root)
    if check_only:
        if contents(root / LOCK) != text and not any(d.severity == "error" for d in found):
            # Key order, spacing or escapes: --check passes only where sync would write nothing.
            found.append(Diagnostic("SL-SYNC-004", "is not in the form sync writes; run `stringline sync`", str(LOCK)))
        found += [Diagnostic("SL-SYNC-004", ("is missing" if not os.path.lexists(root / path) else "cannot be read"
                                             if contents(root / path) is None else "differs from what sync writes")
                             + "; run `stringline sync`", str(path)) for path in changed]
        found += [Diagnostic("SL-SYNC-004", "is not a file sync writes; run `stringline sync`, which removes it",
                             shown(str(path), "file")) for path in extra]
        return found, lines
    at = LOCK
    try:
        for at, data in changed.items():
            guarded(at, root=root, make=True)
            replace(root / at, data)
            lines.append(f"sync: wrote {at}")
        for at in extra:
            guarded(at, root=root)
            (root / at).unlink()
            lines.append(f"sync: removed {shown(str(at), 'file')}")
        if contents(root / LOCK) != text:
            at = LOCK
            replace(root / LOCK, text)
            lines.append(f"sync: wrote {LOCK}")
    except Invalid as error:
        return found + [Diagnostic(error.code, str(error), error.file)], lines
    except OSError as error:
        return found + [Diagnostic("SL-LOCK-007", f"cannot be {'removed' if at in extra else 'written'}: {reason(error)}; fix it "
                           "and run `stringline sync`", shown(str(at), "file"))], lines
    return found, lines
