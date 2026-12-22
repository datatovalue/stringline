"""Command line for checking a Stringline estate."""
import argparse
import contextlib
import errno
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import yaml

from . import __version__, agents, federation
from .checker import Estate, HANDLE, PIN, WORKFLOW, cedar_entities, check, git, hidden, manifest, read_manifest, visible
from .full import estate_binaries, full_check, semantic_reader
from .diagnostics import Diagnostic, InputError, Invalid, git_failure, reason
from .checker_events import EVENT_FILE
from .event_schema import SHARED_DIR
from .tools import install_tools

TOKENS = {"@STRINGLINE_VERSION@": __version__, "@STRINGLINE_PIN@": PIN}
# Variables that point Git at a repository; with one set, "not a git repository" means Git cannot read it.
GIT_OVERRIDES = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_WORK_TREE"}
COMMANDS = ("check", "index", "sync", "export", "init", "agents", "install-tools", "data-dir", "version")
# The owner in a GitHub remote: scp-like git@github.com:OWNER/REPO, or an https or ssh URL, credentials and a port
# allowed. A port is no owner, and an owner needs a repository after it.
GITHUB_OWNER = re.compile(r"(?:[^/@:]+@(?ai:github\.com):|(?:https|ssh)://(?:[^/@]+@)?(?ai:github\.com)(?::[0-9]+)?/)"
                          r"([A-Za-z0-9-]+)/[^/\s]+")
# A Git revision as --base takes it, such as origin/main, HEAD~1 or main@{upstream}: never a URL, an option or an
# absolute path, so it may be printed.
REVISION = re.compile(r"(?![-/])(?:[A-Za-z0-9_./~^{}-]|@(?![^{]))+")


class Usage(Exception):
    """A command line argparse rejects; usage is the text argparse would print with it."""

    def __init__(self, message, usage):
        super().__init__(message)
        self.usage = usage


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Usage(f"{self.prog}: error: {message}", self.format_usage())


def has_history(root):
    """Say whether HEAD names a commit; only a tree outside Git or on an unborn branch has none."""
    root = root.resolve()
    try:
        git("rev-parse", "--verify", "--quiet", "HEAD^{commit}", root=root)
        return True
    except subprocess.CalledProcessError as error:
        # Git also says "not a git repository" for a missing object store or an unreadable .git.
        if (error.returncode == 128 and "not a git repository (or any" in error.stderr
                and not GIT_OVERRIDES & os.environ.keys()
                and not any(os.path.lexists(path / ".git") for path in (root, *root.parents))):
            return False
        # Unborn: HEAD names a branch with no ref yet. show-ref exits 1 for a missing ref and 128 for a broken one.
        branch = subprocess.run(["git", "-C", root, "symbolic-ref", "--quiet", "HEAD"], cwd=root,
                                capture_output=True, text=True).stdout.strip()
        if error.returncode == 1 and branch and subprocess.run(["git", "-C", root, "show-ref", "--verify", "--quiet", branch],
                                                               cwd=root, capture_output=True).returncode == 1:
            return False
        reason = git_failure(error) if error.stderr.strip() else "HEAD names no commit"
        raise Invalid(f"cannot read Git history: {reason}", code="SL-GIT-003") from None


def compared_files(root, files, full):
    """The base files a breaking-change check compares, out of files, a dict of each path and whether it is a link.
    A removed event major or, with --full, a removed contract or OpenAPI document is itself a breaking change. Plain
    check compares a contract or sink profile with the file now at its path, and a removed profile's payload schemas."""
    payloads = any(path.match("sinks/schemas/*.schema.yaml") for path, link in files.items() if not link)

    def compared(path, link):
        if hidden(path) or path.parent == SHARED_DIR:
            return False
        layer, depth = path.parts[0], len(path.parts)
        if layer == "events":
            return depth == 3 and bool(EVENT_FILE.fullmatch(path.name))
        # Git holds a symbolic link, not what it led to, so the other checks never read one.
        if link:
            return False
        return ((layer == "contracts" and depth == 3 and path.name.endswith(".odcs.yaml") and (full or (root / path).exists()))
                or (layer == "sinks" and depth == 2 and path.suffix == ".yaml" and (payloads or (root / path).exists()))
                or (full and layer == "services" and depth == 3 and path.name == "openapi.yaml"))

    return [path for path, link in files.items() if compared(path, link)]


def merge_base(root, ref, *, note_clean=True, full=False):
    """Return the commit to diff against, or None outside Git or on an unborn branch, and the notes on it.
    full says whether check --full also compares OpenAPI documents."""
    if not has_history(root):
        if ref != "HEAD":
            raise Invalid(f"--base {ref} needs Git history", code="SL-GIT-003")
        return None, [Diagnostic("SL-GIT-001", "no Git history; breaking-change checks skipped", severity="note")]
    try:
        # A force push can replace a commit outside the new branch's ancestry.
        if ref == os.getenv("STRINGLINE_PUSH_BEFORE") and re.fullmatch(r"[a-f0-9]{40}", ref):
            base = git("rev-parse", "--verify", ref + "^{commit}", root=root).strip()
        else:
            base = git("merge-base", "HEAD", ref, root=root).strip()
        listed = git("ls-tree", "--name-only", base, "--", "stringline.yaml", root=root).strip()
        # The layers check and check --full compare these files with the base, which can hold them without a
        # stringline.yaml. Placeholders such as events/.gitkeep compare nothing.
        entries = git("ls-tree", "-r", "-z", base, "--", "events", "contracts", "sinks", "services",
                      text=False, root=root).split(b"\0")
        held = {Path(os.fsdecode(name)): mode.startswith(b"120000 ")
                for mode, _, name in (entry.partition(b"\t") for entry in entries if entry)}
        compared = listed or compared_files(root, held, full)
        # The estate's place in its repository, never on this machine.
        prefix = git("rev-parse", "--show-prefix", root=root).strip()
    except subprocess.CalledProcessError as error:
        raise Invalid(f"cannot find the merge base of HEAD and {ref}: {git_failure(error)}", code="SL-GIT-003") from None
    if not compared:
        return base, [Diagnostic("SL-GIT-002", f"{ref} has no {prefix}stringline.yaml; breaking-change checks compare nothing",
                                 severity="note")]
    if note_clean and base == git("rev-parse", "HEAD", root=root).strip():
        # Git can warn about an unreadable directory while reporting a successful, empty status.
        status = subprocess.run(["git", "-C", root, "status", "--porcelain", "--untracked-files=normal", "--", "."],
                                cwd=root, capture_output=True, check=True, env=os.environ | {"LC_ALL": "C"})
        if any(line.startswith((b"warning:", b"error:", b"fatal:")) for line in status.stderr.splitlines()):
            raise Invalid("cannot read the estate's Git status", code="SL-GIT-003")
        if not status.stdout:
            return base, [Diagnostic("SL-GIT-004", "base is HEAD and the estate is clean; no changes to compare",
                                     severity="note")]
    return base, []


def data_dir():
    path = files("stringline") / "data"
    if not isinstance(path, Path):
        raise InputError("packaged data is not on the filesystem; install Stringline as a wheel or from source")
    return path


def template(source, target, relative=Path()):
    """Yield (template entry, destination, path relative to the estate), parents before children."""
    for item in sorted(source.iterdir()):
        yield item, target / item.name, relative / item.name
        if item.is_dir():
            yield from template(item, target / item.name, relative / item.name)


def rendered(item, org="", directory="."):
    text = item.read_text(encoding="utf-8")
    if "@UV_VERSION@" in text:
        text = text.replace("@UV_VERSION@", (data_dir() / "uv-version.txt").read_text(encoding="utf-8").strip())
    # The directory stands in a double-quoted YAML string, which takes JSON's escapes.
    for token, value in (TOKENS | {"@STRINGLINE_ORG@": org, "@STRINGLINE_DIR@": json.dumps(directory)[1:-1]}).items():
        text = text.replace(token, value)
    return text


def handle(value):
    """value if it is a GitHub handle as stringline.yaml takes it: lowercase, at most 39 characters."""
    return value if len(value) <= 39 and re.fullmatch(HANDLE, value) else None


def git_at(target, *args):
    """What Git prints for args in target, or its nearest existing parent; "" when Git fails or is missing."""
    while not target.exists():
        target = target.parent
    try:
        return subprocess.run(["git", "-C", target, *args], cwd=target, capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def origin_owner(target):
    """The lowercased owner of the origin remote if it is on GitHub, else ""; nothing of the URL is printed."""
    match = GITHUB_OWNER.match(git_at(target, "remote", "get-url", "origin"))
    return (match and handle(match[1].lower())) or ""


def estate_workflow(target):
    """The workflow's repository root and the estate path its jobs run in."""
    top = git_at(target, "rev-parse", "--show-toplevel")
    root = Path(top) if top and target.is_relative_to(top) else target
    return root, target.relative_to(root)


def estate_template_files(target, workflow_root, prefix):
    """The files managed as a whole, at the same locations for update and drift checks."""
    source = data_dir() / "template"
    expected = {target / name: rendered(source / name).encode()
                for name in ("Makefile", "requirements-stringline.txt")}
    expected.update({target / name / agents.SKILL: agents.skill() for name in agents.SKILL_DIRS})
    expected[workflow_root / WORKFLOW] = rendered(source / WORKFLOW, directory=prefix.as_posix()).encode()
    return expected


def updated_pin(text):
    """Splice the top-level pin value, leaving every other byte in the manifest alone."""
    node = yaml.compose(text)
    key, value = next((key, value) for key, value in node.value if key.value == "stringline")
    start, end = value.start_mark.index, value.end_mark.index
    separator = text[key.end_mark.index:start]
    # A YAML alias's node can point elsewhere in the document. Refuse shared or multiline values.
    if (value.start_mark.line != value.end_mark.line
            or not re.fullmatch(r"[ \t]*:(?:[ \t]*(?:#[^\r\n]*)?(?:\r\n|[\r\n]))*[ \t]*", separator)
            or value.style not in ('"', "'") or text[start] != value.style):
        raise InputError(f'init: use a quoted literal for the stringline pin, e.g. stringline: "{PIN}"')
    return text[:start] + f'"{PIN}"' + text[end:]


def update(typed):
    target = typed.resolve()
    if not target.is_dir():
        raise InputError(f"init: {typed} is not a directory")
    workflow_root, prefix = estate_workflow(target)

    def shown(path):
        return os.path.relpath(path, target)

    def matches_template(current, expected):
        return current is not None and current.replace(b"\r\n", b"\n") == expected.replace(b"\r\n", b"\n")

    def existing(path, root, *, expected_skill=None):
        if link := agents.link_below(root, path.relative_to(root)):
            # Full checks accept shared skills. A current one needs no write.
            if expected_skill is not None:
                with contextlib.suppress(OSError):
                    if path.is_file() and matches_template(path.read_bytes(), expected_skill):
                        return expected_skill
            raise InputError(f"init: {shown(link)} is a symlink; update its source or replace the link")
        directory = next(part for part in path.parents if part.exists())
        if not directory.is_dir():
            raise InputError(f"init: {shown(directory)} is not a directory")
        if path.exists() and not path.is_file():
            raise InputError(f"init: {shown(path)} is not a regular file")
        return path.read_bytes() if path.exists() else None

    pin_path = target / "stringline.yaml"
    current_pin = existing(pin_path, target)
    if current_pin is None:
        raise InputError("init: --update needs an existing stringline.yaml")
    text = current_pin.decode("utf-8")
    settings, problem = manifest(text, any_release=True)
    if problem:
        raise Invalid(problem.message, problem.file, problem.code)
    if "org" not in settings and "estate" not in settings:
        raise InputError("init: stringline.yaml must set org: for an estate or estate: for a linked repository")
    new_pin = updated_pin(text).encode() if settings["stringline"] != PIN else current_pin
    originals = {pin_path: current_pin}
    skill_paths = set()
    if "estate" in settings:
        if prefix.parts:
            raise InputError("init: linked workflows run at the repository root; update from the linked repository root")
        source = data_dir() / "link"
        expected = {workflow_root / ".github/workflows" / name: (source / name).read_bytes()
                    for name in ("stringline-check.yml", "stringline-sync.yml")}
    else:
        expected = estate_template_files(target, workflow_root, prefix)
        skill_paths = {target / name / agents.SKILL for name in agents.SKILL_DIRS}
        agent_path = target / "AGENTS.md"
        current_agents = existing(agent_path, target)
        originals[agent_path] = current_agents
        agent_text = "# Agents\n" if current_agents is None else current_agents.decode("utf-8")
        expected[agent_path] = agents.with_block(agent_text, "AGENTS.md").encode()
    changes = []
    for path, new in (expected | {pin_path: new_pin}).items():
        if path in originals:
            current = originals[path]
        else:
            current = existing(path, target if path.is_relative_to(target) else workflow_root,
                               expected_skill=new if path in skill_paths else None)
            if matches_template(current, new):
                continue
        if current != new:
            agents.check_writable(path, current, new, shown)
            changes.append((path, new))
    agents.write_files(changes, shown, command="init")
    for path, _ in changes:
        print(f"init: wrote {shown(path)}")
    print(f"init: {'updated to' if changes else 'already current for'} Stringline {__version__}")


def init(typed, org=None):
    """Add the estate files a new or existing directory lacks, in place; never overwrite, and list what was added and kept.

    org goes into a new stringline.yaml; without it, the owner of a GitHub origin remote does.
    """
    target = typed.resolve()
    if target.exists() and not target.is_dir():
        raise InputError(f"init: {typed} is not a directory")
    if org is not None and not handle(org):
        raise InputError(f"init: --org must be a GitHub organization handle, lowercase, matching {HANDLE}, e.g. acme")
    inferred = org is None
    org = origin_owner(target) if inferred else org
    # The estate's directory in its repository, or None at the root or outside Git.
    top, prefix = estate_workflow(target)
    prefix = prefix if prefix.parts else None
    # (destination, path in the estate, bytes or None for a directory), parents before children.
    entries = [(path, relative, None if item.is_dir() else
                (agents.with_block(rendered(item), path) if relative == Path("AGENTS.md") else
                 rendered(item, org, prefix.as_posix() if prefix else ".")).encode())
               for item, path, relative in template(files("stringline") / "data" / "template", target)]
    if prefix:
        # GitHub runs workflows from the repository root alone and reads no CODEOWNERS in a subdirectory.
        up = Path(os.path.relpath(top, target))
        moved = {Path(".github"), Path(".github/workflows"), Path(WORKFLOW)}
        entries = [(Path(top) / relative, up / relative, content) if relative in moved else (path, relative, content)
                   for path, relative, content in entries if relative != Path("CODEOWNERS")]
    # What `stringline agents install --repo` adds; the estate's `make check` keeps it current.
    for name in agents.SKILL_DIRS:
        skill = Path(name) / agents.SKILL
        entries += [(target / directory, directory, None) for directory in reversed(skill.parents[:-1])]
        entries.append((target / skill, skill, agents.skill()))
    # A file where the estate needs a directory, or the reverse, stops init before it writes anything.
    # A symlinked directory would make init write outside the estate.
    conflicts = [str(relative) for path, relative, content in entries
                 if os.path.lexists(path) and (content is None) != (path.is_dir() and not path.is_symlink())]
    if conflicts:
        raise InputError(f"init: nothing written; {typed} has a file where the estate needs a directory, "
                         f"or the reverse: {', '.join(conflicts)}")
    created, added, kept = [], [], []
    try:
        if not target.exists():
            target.mkdir(parents=True)
            created.append(target)
        for path, relative, content in entries:
            if os.path.lexists(path):
                if content is not None:
                    same = path.is_file() and path.read_bytes() == content
                    kept.append(f"kept {relative}" + ("" if same else " (differs from the template; merge it by hand)"))
            elif content is None:
                path.mkdir()
                created.append(path)
            # .gitkeep only keeps a new empty directory in Git.
            elif path.name != ".gitkeep" or path.parent in created:
                with path.open("xb") as file:
                    created.append(path)
                    file.write(content)
                added.append(f"added {relative}")
    except BaseException:
        # Remove only what this run created, children first, so no partial estate is left behind.
        for path in reversed(created):
            with contextlib.suppress(OSError):
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
        raise
    print(f"init: wrote a Stringline {__version__} estate to {typed}" if not kept else
          f"init: added the missing files of a Stringline {__version__} estate to {typed}")
    print("\n".join(added + kept))
    if "added stringline.yaml" in added and inferred and org:
        print(f"init: org {org}, the owner of the GitHub origin remote; check it in stringline.yaml")
    # init never rewrites stringline.yaml, so a rerun with --org would change nothing.
    set_org = "set org in stringline.yaml, " if "added stringline.yaml" in added and not org else ""
    owner_rules = (f"the repository's CODEOWNERS for /{prefix.as_posix()}/, CODEOWNERS itself, and /{WORKFLOW} (or use a * rule)"
                   if prefix else "CODEOWNERS")
    print(f"next: {set_org}configure a reviewer in {owner_rules}, then run make check in {typed}")
    if prefix:
        print(f"next: run `stringline agents install --repo {shlex.quote(os.path.normpath(typed / up))}` so agents at "
              "the repository root find the skill")


def clone(value):
    """An --from value, ALIAS=CLONE, as (alias, absolute path); relative to where stringline runs."""
    # Nothing typed here is printed: a URL in it may carry a token.
    alias, _, path = value.partition("=")
    if not (re.fullmatch(r"[a-z][a-z0-9_-]*", alias) and path):
        raise argparse.ArgumentTypeError("expected ALIAS=CLONE, e.g. estate=../data-estate")
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]+:|[^/:]+@", path):
        raise argparse.ArgumentTypeError(f"{alias} must be a local path, not a URL; start a relative path with ./")
    return alias, Path(path).resolve()


def parse(argv):
    # Abbreviations would let --js through as --json unseen by output(); spell options out.
    root = Parser(add_help=False, allow_abbrev=False)
    root.add_argument("--root", type=Path, default=argparse.SUPPRESS,
                      help="estate directory (default: current directory)")
    base = Parser(add_help=False, parents=[root], allow_abbrev=False)
    base.add_argument("--base", default="HEAD", help="Git ref to diff breaking changes against (default: HEAD)")
    base.add_argument("dir", nargs="?", type=Path, help="estate directory, as --root takes it")
    parser = Parser(prog="stringline", description=__doc__, parents=[root], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    check_ = commands.add_parser("check", parents=[base], allow_abbrev=False,
                                 help="check references, naming, evolution, sinks and CODEOWNERS")
    check_.add_argument("--full", action="store_true",
                        help="also run the external estate validators and check the template and agent files")
    check_.add_argument("--json", action="store_true", help="print the diagnostics as a JSON array on every exit")
    index = commands.add_parser("index", parents=[base], allow_abbrev=False,
                                help="print definitions, references and diagnostics as JSON")
    index.add_argument("--cedar", action="store_true", help="print Cedar entities instead of the index; nothing on errors")
    sync = commands.add_parser("sync", parents=[root], allow_abbrev=False,
                               help="write stringline.lock.json and the event schemas and dataset contracts from "
                                    "the estate that stringline.yaml pins")
    sync.add_argument("--check", action="store_true",
                      help="change nothing; exit 1 if the lock or a synced file differs from what sync writes")
    sync.add_argument("--from", dest="clones", action="append", type=clone, default=[], metavar="ALIAS=CLONE",
                      help="read the pinned commit from a local clone's objects, never its working tree")
    export = commands.add_parser("export", parents=[root], allow_abbrev=False,
                                 help="write the working estate's schemas and contracts with the same layout as sync")
    export.add_argument("--to", type=Path, required=True, metavar="DIR", help="destination relative to the caller")
    export.add_argument("--check", action="store_true", help="change nothing; exit 1 if the exported files differ")
    init_ = commands.add_parser("init", allow_abbrev=False, help="initialize an estate or add missing files to an existing repository")
    init_.add_argument("dir", type=Path, nargs="?", help="directory (default: current directory with --update)")
    mode = init_.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true", help="refresh the managed files in an estate or linked repository")
    mode.add_argument("--org", metavar="HANDLE",
                       help="GitHub organization handle for a new stringline.yaml (default: the owner of a GitHub origin)")
    agents_ = commands.add_parser("agents", allow_abbrev=False, help="install the stringline skill for coding agents")
    install = agents_.add_subparsers(dest="action", required=True).add_parser(
        "install", allow_abbrev=False, help="install the skill for your user or a repository; rerun to update in place")
    where = install.add_mutually_exclusive_group(required=True)
    where.add_argument("--global", dest="global_", action="store_true",
                       help="into ~/.agents/skills and ~/.claude/skills ($CLAUDE_CONFIG_DIR/skills when set)")
    where.add_argument("--repo", type=Path, nargs="?", const=Path(), metavar="DIR",
                       help="into DIR/.agents/skills and DIR/.claude/skills, plus a block in DIR/AGENTS.md (default: .)")
    install.add_argument("--estate", metavar="OWNER/REPO",
                         help="with --repo, name the estate this repository declares its data in, in its AGENTS.md block")
    install.add_argument("--no-skill", dest="skill_files", action="store_false",
                         help="with --repo, write the AGENTS.md block alone, for a repository that ships its own skills")
    install.add_argument("--check", action="store_true",
                         help="change nothing; exit 1 if the skill or block is missing or differs from this release")
    tools = commands.add_parser("install-tools", allow_abbrev=False, help="download and verify the pinned validator binaries")
    tools.add_argument("--estate", action="store_true", help="install only binaries used by the current estate's layers")
    commands.add_parser("data-dir", allow_abbrev=False, help="print the packaged meta-schemas and vendored schemas directory")
    commands.add_parser("version", allow_abbrev=False, help="print the Stringline version")
    args = parser.parse_args(argv)
    if "root" in args and args.command in {"init", "agents", "install-tools", "data-dir", "version"}:
        parser.error(f"--root does not apply to {args.command}")
    if args.command == "init" and args.dir is None and not args.update:
        init_.error("the following arguments are required: dir")
    if args.command == "agents":
        for flag, given in (("--estate", args.estate is not None), ("--no-skill", not args.skill_files)):
            if given and args.global_:
                parser.error(f"{flag} needs --repo")
        # A rejected value is never printed: a URL in it may carry a token.
        if args.estate is not None and not federation.REPO.fullmatch(args.estate):
            parser.error("--estate takes OWNER/REPO, such as acme/data-estate")
    if "base" in args and not REVISION.fullmatch(args.base):
        parser.error("--base takes a Git revision, such as origin/main or HEAD~1")
    if args.command in {"check", "index"} and args.dir is not None:
        if "root" in args:
            parser.error("name the estate as DIR or --root, not both")
        args.root = args.dir
    return args


def output(argv):
    """How this command line reports: "check" for a JSON array, "index" for the JSON index, None for text."""
    command, skip = None, False
    for arg in argv:
        if skip or arg in {"--root", "--base"}:
            skip = not skip
        elif arg in COMMANDS:
            command = arg
            break
    if command == "check" and "--json" in argv:
        return "check"
    if command == "index" and "--cedar" not in argv:
        return "index"
    return None


def emit(mode, diagnostics, index=None):
    """Print diagnostics as mode asks: JSON on stdout, or one line each on stderr."""
    if mode == "check":
        print(json.dumps([d.json() for d in diagnostics], indent=2))
        return
    if mode == "index":
        print(json.dumps({"definitions": index or {}, "diagnostics": [d.json() for d in diagnostics]}, indent=2))
    for diagnostic in diagnostics:
        print(diagnostic, file=sys.stderr)


def run(argv):
    args = parse(argv)
    if args.command == "version":
        print(f"stringline {__version__}")
        return 0
    if args.command == "data-dir":
        print(data_dir())
        return 0
    if args.command == "install-tools":
        if args.estate:
            try:
                names = estate_binaries(Path.cwd())
            except Invalid as error:
                raise Invalid(str(error), error.file, "SL-TOOL-002") from None
            except OSError as error:
                raise Invalid(reason(error), code="SL-TOOL-002") from None
            install_tools(names)
        else:
            install_tools()
        return 0
    if args.command == "init":
        if args.update:
            update(args.dir or Path())
        else:
            init(args.dir, args.org)
        return 0
    if args.command == "agents":
        agents.install(None if args.global_ else args.repo, check=args.check, estate=args.estate,
                       skill_files=args.skill_files)
        return 0
    typed = getattr(args, "root", Path())
    root = typed.resolve()
    if not root.is_dir():
        raise InputError(f"{typed} is not a directory" if getattr(args, "dir", None) else f"--root {typed} is not a directory")
    if args.command == "export":
        destination = args.to.absolute()
    if os.name == "posix" and typed != Path("."):
        # resolve() can retain the typed case on a case-insensitive volume. Get the
        # physical cwd as before, including on search-only directories, in a child.
        # Isolated startup keeps the estate and its Python configuration out of imports.
        physical = subprocess.run([sys.executable, "-I", "-S", "-c", "import os; os.write(1, os.getcwdb())"],
                                  cwd=root, capture_output=True)
        if physical.returncode:
            raise OSError(errno.EIO, "cannot determine the estate's physical directory")
        root = Path(os.fsdecode(physical.stdout))
    else:
        # Traversing "." requires search permission on the estate directory itself.
        os.stat(os.path.join(root, "."))
    estate = Estate(root)
    # One reading of stringline.yaml picks the mode: a linked repository sets estate, an estate org.
    settings, problem = read_manifest(estate.read)
    linked = problem is None and "estate" in settings
    pin_notes = federation.pin_warnings(root, settings) if linked and args.command != "export" else []
    if args.command == "sync":
        clones = dict(args.clones)
        if len(clones) < len(args.clones):
            raise InputError("sync: --from names one alias twice")
        if problem is None and not linked:
            raise InputError("sync: stringline.yaml pins no estate; a linked repository sets estate: "
                             "<owner>/<repo>@<commit SHA>")
        diagnostics, lines = ([problem], []) if problem else federation.sync(root, settings, args.check, clones)
        emit(None, pin_notes + diagnostics)
        if lines:
            print("\n".join(lines))
        return int(any(d.severity == "error" for d in diagnostics))
    # A stringline.yaml that cannot be read fails before any Git history is read.
    if problem:
        emit(output(argv), [problem])
        return 1
    # A linked repository is checked offline, without comparing Git history, so --base does not apply there.
    if linked and args.command == "check":
        diagnostics, status, summary = federation.check(root, settings)
        emit(output(argv), pin_notes + diagnostics)
        if status == 0 and not args.json:
            print(summary)
        return status
    if linked and args.command == "export":
        emit(None, [Diagnostic("SL-LINK-001", "a linked repository has no working estate; run export in the estate",
                               "stringline.yaml")])
        return 2
    if linked and args.cedar:
        emit(None, pin_notes + [Diagnostic("SL-LINK-001", "a linked repository has no Cedar entities; run index --cedar "
                                           "in the estate", "stringline.yaml")])
        return 2
    if linked:
        diagnostics, index = federation.index(root, settings)
        emit(output(argv), pin_notes + diagnostics, index)
        return int(any(d.severity == "error" for d in diagnostics))
    # Export validates the working estate and reports unreadable destinations at the typed path.
    base, notes = (merge_base(root, "HEAD", note_clean=False) if args.command == "export"
                   else merge_base(root, args.base, full=args.command == "check" and args.full))
    contracts = {}
    read = federation.contract_reader(estate, contracts) if args.command == "export" else estate.read
    documents = {}
    if args.command == "check" and args.full:
        read = semantic_reader(estate, documents)
    reviewed = os.getenv("SCHEMA_CHANGE_REVIEWED") == "1"
    diagnostics, index, cedar, exported = check(estate, base, read=read, reviewed=reviewed, parsed=(settings, problem))
    diagnostics = notes + diagnostics
    failed = any(d.severity == "error" for d in diagnostics)
    if args.command == "export" and not failed:
        diagnostics += federation.export_files(estate, exported, contracts, destination, args.to, args.check)
        failed = any(d.severity == "error" for d in diagnostics)
    steps = []
    if args.command == "check" and args.full:
        # Ossie follows mapping IRIs. Withhold an unreadable document or an
        # invalid mapping, keeping independent models and namespaces available.
        for diagnostic in diagnostics:
            path = Path(diagnostic.file or "")
            if path.parent == Path("semantic") and (diagnostic.code.split("-")[1] == "READ"
                    or diagnostic.code == "SL-SEM-002"
                    or path.name.endswith(".mapping.yaml") and diagnostic.code == "SL-ONT-006"):
                documents.pop(path.name, None)
        expected = estate_template_files(root, *estate_workflow(root))
        extra, steps = full_check(root, base, data_dir(), documents, expected=expected, reviewed=reviewed)
        diagnostics += extra
    emit(output(argv), diagnostics, index)
    if args.command == "index" and args.cedar and not failed:
        print(json.dumps(list(cedar_entities(*cedar)), indent=2))
    elif args.command == "check" and not args.json and not failed:
        hint = ""
        if not args.full and (visible(root, "semantic/*.ontology.yaml") or visible(root, "semantic/*.mapping.yaml")):
            hint = "; stringline check --full checks Ossie's rules"
        # Say so when there was nothing to compare against, so a clean base never reads as a passed comparison.
        uncompared = [d for d in notes if d.code in {"SL-GIT-001", "SL-GIT-002", "SL-GIT-004"}]
        passed = ("typed references, sink fixtures and CODEOWNERS passed; breaking changes not compared: "
                  f"{uncompared[0].message} ({uncompared[0].code})" if uncompared
                  else "typed references, event compatibility, sink fixtures and CODEOWNERS passed")
        print(f"check: {len(index)} definitions; {passed}{hint}")
    if steps and not args.json:
        print("\n".join(steps))
    return int(any(d.severity == "error" for d in diagnostics))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    mode = output(argv)
    try:
        sys.exit(run(argv))
    except Usage as error:
        if mode is None:
            sys.stderr.write(error.usage)
        emit(mode, [Diagnostic("SL-CLI-001", str(error))])
        sys.exit(2)
    except (Invalid, KeyError, AttributeError, OSError, TypeError, ValueError, yaml.YAMLError,
            subprocess.CalledProcessError) as error:
        if (os.getenv("STRINGLINE_DEBUG") == "1" and not isinstance(error, InputError)
                and isinstance(error, (KeyError, AttributeError, TypeError, ValueError))):
            raise
        code = (error.code if isinstance(error, Invalid) else
                "SL-GIT-003" if isinstance(error, subprocess.CalledProcessError) else
                "SL-CLI-001" if isinstance(error, ValueError) else "SL-CLI-002")
        # Git's own words may hold a configured URL and its token; a system error's repeat the path as written.
        message = (f"git {error.cmd[3]} failed: {git_failure(error)}" if isinstance(error, subprocess.CalledProcessError)
                   else reason(error) if isinstance(error, OSError) else str(error).strip())
        emit(mode, [Diagnostic(code, message, where="stringline")])
        sys.exit(1)


if __name__ == "__main__":
    main()
