"""Install the stringline agent skill, and the AGENTS.md block that points at it."""
import contextlib
from importlib.resources import files
import itertools
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile

from . import __version__
from .diagnostics import InputError, reason

# Codex and Gemini CLI read .agents/skills; Claude Code reads only its own .claude/skills.
SKILL_DIRS = (".agents", ".claude")
SKILL = Path("skills/stringline/SKILL.md")
BLOCK = """<!-- stringline:begin (managed by stringline agents install) -->
Before adding or changing events, tracking, tables, datasets, metrics, sinks,
APIs or schemas, use the `stringline` skill: find the Stringline estate,
declare the change there first, then implement and run its checks.
<!-- stringline:end -->
"""
# A marker is a whole line: the begin marker may carry a note, the end marker nothing.
BEGIN = re.compile(r"<!-- stringline:begin(?:[ \t]+(?:(?!-->)[^\r\n])*)?-->[ \t]*\r?\n?")
END = re.compile(r"<!-- stringline:end[ \t]*-->[ \t]*\r?\n?")
# A line that starts like a marker, even indented or with text after it, must be one.
MARKER = re.compile(r"^[ \t]*<!-- stringline:(?:begin|end)\b", re.MULTILINE)


def with_block(text, path, estate=None):
    """Return text with the managed block, naming estate if given, added at the end or replaced in place, keeping
    every other byte."""
    lines = re.split(r"(?<=\n)", text)
    markers = [i for i, line in enumerate(lines) if MARKER.match(line)]
    # Keep the file's line ending, so a CRLF checkout gets a CRLF block.
    newline = "\r\n" if re.match(r"[^\n]*\r\n", text) else "\n"
    block = BLOCK if estate is None else BLOCK.replace(
        "\n<!-- stringline:end", f"\nThis repository's Stringline estate is `{estate}`.\n<!-- stringline:end")
    block = block.replace("\n", newline)
    if not markers:
        gap = "" if not text or text.endswith(("\n\n", "\n\r\n")) else newline if text.endswith("\n") else newline * 2
        return text + gap + block
    if len(markers) == 2 and BEGIN.fullmatch(lines[markers[0]]) and END.fullmatch(lines[markers[1]]):
        return "".join(lines[:markers[0]]) + block + "".join(lines[markers[1] + 1:])
    raise InputError(f"{path}: expected one <!-- stringline:begin ... <!-- stringline:end block, "
                     "each marker on a line of its own; fix the markers by hand")


def skill():
    """The packaged SKILL.md, byte for byte."""
    return files("stringline").joinpath("data", "skill", "stringline", "SKILL.md").read_bytes()


def real(path):
    """path with every link in it resolved in filesystem order, so `..` after a link leaves the link's target."""
    try:
        return Path(os.path.realpath(path, strict=True))
    except OSError as error:  # missing, or a symlink loop
        raise InputError(f"{path}: {error.strerror}") from error


def tool_root(path):
    """A tool's directory, such as ~/.claude, resolved strictly; one that does not exist yet, through its parent.

    The path is first looked up as given, as an agent would: realpath() takes `x/..` as the directory holding x
    without checking that x can be traversed, or is a directory at all.
    """
    path = Path(os.path.expanduser(path))
    try:
        os.stat(path)
        return real(path)
    except FileNotFoundError:
        if os.path.lexists(path):  # a dangling link
            raise InputError(f"{path}: No such file or directory") from None
    except OSError as error:  # such as a directory that cannot be traversed, or a file before `..`
        raise InputError(f"{path}: {error.strerror}") from error
    try:
        parent = os.stat(path.parent)
    except OSError as error:
        raise InputError(f"{path.parent}: {error.strerror}") from error
    if not stat.S_ISDIR(parent.st_mode) or not os.access(path.parent, os.X_OK):
        raise InputError(f"{path.parent} is not a directory it can enter")
    return real(path.parent) / path.name


def link_below(root, relative):
    """The first symlink on the way from root down to root / relative, or None."""
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            return path
        if not path.exists():  # nothing exists below it
            return None
    return None


def read(path, name):
    """path's text, or None if it is missing; the InputError for one that cannot be read calls it name."""
    try:
        return path.read_bytes().decode("utf-8")  # bytes, so line endings survive
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise InputError(f"{name} is not UTF-8 text") from error
    except OSError as error:  # such as a directory, or a symlink loop
        raise InputError(f"{name}: {error.strerror}") from error


def stage(path, data):
    """Write a temporary sibling with the destination's eventual mode."""
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    else:  # what open() would give a new file
        umask = os.umask(0o022)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.chmod(tmp, mode)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return Path(tmp)


def move_aside(path):
    """Save an existing destination under a unique sibling name without rewriting it."""
    fd, backup = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".bak")
    try:
        os.close(fd)
        os.replace(path, backup)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(backup)
        raise
    return Path(backup)


def target_location(path):
    """Identify a planned file by its nearest existing parent and the path below it."""
    for parent in path.parents:
        try:
            found = parent.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            # The install preflight reports unreadable paths.
            return None
        return (found.st_dev, found.st_ino), path.relative_to(parent)


def write_files(changes, shown, *, command):
    """Apply the validated plan and undo successful changes if a later write fails."""
    created, written = [], []
    try:
        for target, content in changes:
            for directory in reversed(target.parents):
                if directory.is_dir():
                    continue
                try:
                    directory.mkdir()
                except FileExistsError:
                    if not directory.is_dir():
                        raise
                else:
                    created.append(directory)
            temporary = stage(target, content)
            try:
                # Check at write time: an earlier target can have reached this file via another spelling.
                backup = move_aside(target) if target.exists() else None
                if backup is not None:
                    written.append((target, backup))
                os.replace(temporary, target)
                if backup is None:
                    written.append((target, None))
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as error:
        failures = [f"{shown(target)}: {reason(error)}"]
        for path, backup in reversed(written):
            try:
                if backup is None:
                    path.unlink()
                else:
                    os.replace(backup, path)
            except OSError as undo_error:
                failures.append(f"could not roll back {shown(path)}: {reason(undo_error)}")
                if backup is not None:
                    failures.append(f"original file kept at {shown(backup)}")
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError as undo_error:
                failures.append(f"could not remove {shown(directory)}: {reason(undo_error)}")
        raise InputError("; ".join(failures)) from error
    for _, backup in written:
        if backup is not None:
            try:
                backup.unlink()
            except OSError as error:
                print(f"{command}: could not remove backup {shown(backup)}: {reason(error)}", file=sys.stderr)


def check_writable(target, current, new, shown):
    if current == new:
        return
    directory = next(part for part in target.parents if part.exists())
    # Renaming over a file could replace a read-only one; refuse that and an unwritable directory.
    if not os.access(directory, os.W_OK | os.X_OK):
        raise InputError(f"{shown(directory)} is not writable")
    if current is not None and not os.access(target, os.W_OK):
        raise InputError(f"{shown(target)} is read-only")


def install(repo=None, check=False, estate=None, skill_files=True, *, read_file=read, relative_to=None):
    """Install into the user's skill directories, or with repo into that repository and its AGENTS.md, whose block
    names estate if given; without skill_files, into AGENTS.md alone.

    Install writes real files only: before writing anything it refuses a symlink anywhere below the install
    root, the repository or each tool's directory. With check, change nothing and exit 1 if anything is
    missing or differs from this release, reading through links to wherever a file lives.
    """
    skill_md = skill().decode("utf-8")
    if repo is None:
        # Each tool's directory is a root of its own, so it may be a link, as in a dotfiles setup.
        tools = ("~/.agents", os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
        wanted = [(tool_root(tool), SKILL, skill_md) for tool in tools]
        rerun = "--global"

        def shown(path):
            return path
    else:
        if not Path(repo).is_dir():
            raise InputError(f"--repo {repo} is not a directory")
        typed, repo = Path(repo), real(repo)
        wanted = [(repo, name / SKILL, skill_md) for name in SKILL_DIRS if skill_files] + [(repo, Path("AGENTS.md"), None)]
        # Relative to the working directory, so no local path prints.
        rerun = f"--repo {shlex.quote(os.path.relpath(typed, relative_to))}" + (f" --estate {estate}" if estate else "") + \
            ("" if skill_files else " --no-skill")

        def shown(path):
            """A path in the repository relative to it, so no local path prints; one outside it is not named."""
            path = Path(os.path.normpath(path))
            return path.relative_to(repo) if path.is_relative_to(repo) else "a file outside the repository"
    targets = [root / relative for root, relative, _ in wanted]
    locations = {target: target_location(target) for target in targets}

    def collide(a, b):
        if a.is_relative_to(b) or b.is_relative_to(a):
            return True
        if locations[a] is None or locations[b] is None:
            return False
        a_parent, a_path = locations[a]
        b_parent, b_path = locations[b]
        # A shared parent reached by different spellings can still have a file/directory conflict.
        return (a_parent == b_parent and a_path != b_path
                and (a_path.is_relative_to(b_path) or b_path.is_relative_to(a_path)))

    collision = next(((a, b) for a, b in itertools.combinations(targets, 2) if collide(a, b)), None)
    if collision and not check:
        raise InputError(f"{shown(collision[0])} and {shown(collision[1])} would be one file, or one inside the other")
    # Read and validate every target before writing any, so a refusal leaves nothing half installed.
    plan, problems, repairable = [], [], not collision
    for (root, relative, text), target in zip(wanted, targets):
        link = link_below(root, relative)
        source = link and f"{shown(link)} links to {shown(link.parent / os.readlink(link))}"
        if source and not check:
            raise InputError(f"{source}; install writes real files only, so update the source there "
                             "or replace the link with a real file")
        there = f"; {source}, so update the source there" if source else ""
        repairable = repairable and not source
        try:
            directory = next(part for part in target.parents if part.exists())
            if not directory.is_dir():
                raise InputError(f"{shown(directory)} is not a directory")
            current = read_file(target, shown(target))
            # A new AGENTS.md gets a title like an estate's.
            new = text if text is not None else with_block("# Agents\n" if current is None else current, shown(target), estate)
        except InputError as error:  # check lists it with the rest, naming where a linked file lives
            if not check:
                raise
            problems.append(f"agents: {error}{there}")
            repairable = False
            continue
        # A CRLF checkout of the same text is current.
        if current is not None and current.replace("\r\n", "\n") == new.replace("\r\n", "\n"):
            new = current
        if not check:
            check_writable(target, current, new, shown)
        plan.append((target, text, current, new, there))
    if not check:
        write_files(((target, new.encode("utf-8")) for target, _, current, new, _ in plan if new != current),
                    shown, command="agents")
        for target, _, current, new, _ in plan:
            print(f"agents: {shown(target)} is current" if new == current else f"agents: wrote {shown(target)}")
        return
    for target, text, current, new, there in plan:
        if new == current:
            print(f"agents: {shown(target)} is current")
        else:
            state = ("is missing" if current is None else "has no stringline block" if text is None and not MARKER.search(current)
                     else f"differs from Stringline {__version__}")
            problems.append(f"agents: {shown(target)} {state}{there}")
    if problems:
        # Install refuses any link and cannot repair what it cannot read, so suggest it only where it works.
        hint = [f"agents: run `stringline agents install {rerun}`"] if repairable else []
        sys.exit("\n".join(problems + hint))
