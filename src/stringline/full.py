"""Run the pinned estate validators against the same working tree and base as the core."""
import contextlib
from functools import partial
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

from . import agents
from .checker import git, hidden
from .diagnostics import Diagnostic, Invalid, git_failure, reason
from .federation import read_file
from .tools import binary_command

OUTPUT_LIMIT = 64 * 1024


def inside(root, path, *, directory=False):
    """Return the checked path used by the tool. Missing and unreadable inputs are errors."""
    try:
        resolved = Path(os.path.realpath(root / path, strict=True))
        if not resolved.is_relative_to(root):
            raise Invalid("resolves outside the estate", str(path), "SL-TOOL-001")
        if directory:
            if not resolved.is_dir():
                raise Invalid("not a directory", str(path), "SL-TOOL-001")
        elif not resolved.is_file():
            raise Invalid("not a regular file", str(path), "SL-TOOL-001")
        return resolved
    except OSError as error:
        raise Invalid(reason(error), str(path), "SL-TOOL-001") from None


def inputs(root, layer, pattern, *, nested=False):
    """Enumerate visible inputs without silently skipping a directory that cannot be listed."""
    folder = Path(layer)
    if not os.path.lexists(root / folder):
        return []

    def listdir(path):
        try:
            return sorted(entry for entry in path.iterdir() if not entry.name.startswith("."))
        except OSError as error:
            raise Invalid(f"cannot list {path.relative_to(root)}: {reason(error)}",
                          str(path.relative_to(root)), "SL-TOOL-001") from None

    directories = [inside(root, folder, directory=True)]
    if nested:
        directories = [inside(root, path.relative_to(root), directory=True) for path in listdir(directories[0])
                       if path.is_dir() or path.is_symlink() and not path.exists()]
    return [inside(root, path.relative_to(root)) for directory in directories for path in listdir(directory)
            if path.match(pattern)]


def vacuum(root, data):
    apis = inputs(root, "services", "openapi.yaml", nested=True)
    if apis:
        yield ["lint", "-d", "-b", "-r", data / "vacuum.ruleset.yaml", *apis], None


def estate_binaries(root):
    policies = ("cedar",) if inputs(root, "policies", "*.cedar") else ()
    apis = ("oasdiff", "vacuum") if inputs(root, "services", "openapi.yaml", nested=True) else ()
    return policies + apis


def breaking(root, base, layer):
    if not base:
        return
    api = layer == "services"
    pattern = "openapi.yaml" if api else "*.odcs.yaml"
    listed = git("ls-tree", "-r", "-z", "--name-only", base, "--", layer, text=False, root=root)
    for entry in listed.split(b"\0"):
        path = Path(os.fsdecode(entry))
        if len(path.parts) != 3 or hidden(path) or not path.match(pattern):
            continue
        if not os.path.lexists(root / path):
            label = "API" if api else "contract"
            raise Invalid(f"Removed {label}: {path}", str(path), "SL-TOOL-001")
        current = inside(root, path)
        revision = f"{base}:./{path}"
        if api:
            yield ["breaking", revision, current, "--fail-on", "WARN", "--allow-external-refs=false", "--fetch=false"], str(path)
        else:
            with tempfile.NamedTemporaryFile(suffix=".odcs.yaml") as previous:
                subprocess.run(["git", "-C", root, "show", revision], cwd=root, stdout=previous, stderr=subprocess.PIPE, check=True,
                               text=True, env=os.environ | {"LC_ALL": "C"})
                yield ["breaking", "--no-inline-references", previous.name, current], str(path)


def semantic_reader(estate, documents):
    """Keep the semantic documents read by the core, under their estate names."""
    root = estate.root

    def read(path):
        if path.parent != Path("semantic") or not path.name.endswith((".ossie.yaml", ".ontology.yaml", ".mapping.yaml")):
            return estate.read(path)
        # The core checks mapping IRIs against sibling names. Ossie must read the
        # very same documents, even when a sibling was reached through a symlink.
        if path.name not in documents:
            resolved = Path(os.path.realpath(root / path, strict=True))
            if not resolved.is_relative_to(root):
                raise Invalid("resolves outside the estate", str(path), "SL-READ-004")
            documents[path.name] = read_file(resolved)
        # Match Estate.read's text decoding and universal newlines for the core.
        with io.TextIOWrapper(io.BytesIO(documents[path.name])) as text:
            return text.read()

    return read


def semantic(data, documents):
    vendor = data / "vendor/ossie"
    if not documents:
        return
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        for name, content in documents.items():
            (folder / name).write_bytes(content)
        for kind in ("ossie", "ontology", "mapping"):
            paths = sorted(folder.glob(f"*.{kind}.yaml"))
            if paths:
                args = [*paths, "--report"] if kind == "ossie" else ["--schema", vendor / f"ontology/{kind}.json", *paths]
                yield [vendor / "validation/validate.py", *args], None


def cedar(root, action):
    for policy in inputs(root, "policies", "*.cedar"):
        args = (["validate", "--schema", inside(root, Path("policies/schema.cedarschema"))] if action == "validate"
                else ["format", "--check"])
        yield [*args, "--policies", policy], str(policy.relative_to(root))


def read_agent_file(root, target, name):
    # The estate owns AGENTS.md. Managed skills can live in a shared directory.
    if name == Path("AGENTS.md") and os.path.lexists(target):
        target = inside(root, name)
    return agents.read(target, name)


def run_tool(root, command):
    """Drain both streams while retaining only the first 64 KiB, even for a noisy successful validator."""
    output = bytearray()
    truncated = False
    with subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}) as child:
        while chunk := child.stdout.read(65536):
            room = OUTPUT_LIMIT - len(output)
            output.extend(chunk[:room])
            truncated |= len(chunk) > room
        status = child.wait()
    if not status:
        return status, ""
    detail = output.decode("utf-8", "replace").strip()
    # JSON escapes can expand binary or non-ASCII output. Budget the serialized
    # characters, including the truncation notice, so text and JSON both fit.
    if not truncated and len(json.dumps(detail)) - 2 <= OUTPUT_LIMIT:
        return status, detail
    marker = " [output truncated]"
    low, high = 0, len(detail)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(detail[:middle])) - 2 <= OUTPUT_LIMIT - len(marker):
            low = middle
        else:
            high = middle - 1
    return status, (detail[:low] + marker).lstrip()


def tool_command(root, override, default):
    if not override:
        return binary_command(root, default) if isinstance(default, str) else default
    # Try a literal executable first: its path can contain spaces. Otherwise
    # parse the program and its quoted arguments without running a shell.
    search = "" if os.environ.get("PATH") == "" else os.pathsep.join(str(root / entry) for entry in os.get_exec_path())
    literal = str(root / override) if os.path.dirname(override) else override
    if executable := shutil.which(literal, path=search):
        return [executable]
    command = shlex.split(override)
    if not command:
        raise ValueError("empty command")
    return command


def full_check(root, base, data, documents):
    diagnostics, summaries, missing = [], [], set()
    datacontract = (data / "datacontract-requirements.in").read_text(encoding="utf-8").strip()
    uvx = ["uvx", "--isolated", "--python", ">=3.12"]
    for name, tool, default, calls in (
        ("vacuum", "VACUUM", "vacuum", vacuum(root, data)),
        ("oasdiff breaking", "OASDIFF", "oasdiff", breaking(root, base, "services")),
        ("datacontract breaking", "DATACONTRACT",
         [*uvx, "-c", data / "datacontract-requirements.txt", "--from", datacontract, "datacontract"],
         breaking(root, base, "contracts")),
        ("ossie", "OSSIE", [*uvx, "--with-requirements", data / "ossie-requirements.txt", "python"],
         semantic(data, documents)),
        ("cedar validate", "CEDAR", "cedar", cedar(root, "validate")),
        ("cedar format", "CEDAR", "cedar", cedar(root, "format")),
    ):
        if tool in missing:
            continue
        override = os.environ.get(tool)
        ran = False
        previous = len(diagnostics)
        try:
            if tool == "CEDAR" and override == "false":
                if name == "cedar validate" and inputs(root, "policies", "*.cedar"):
                    summaries.append("NOT RUN: Cedar validation is off (CEDAR=false)")
                continue
            for args, file in calls:
                try:
                    command = tool_command(root, override, default)
                except ValueError as error:
                    raise Invalid(f"{name}: {error}", file, "SL-TOOL-001") from None
                try:
                    status, detail = run_tool(root, [*command, *args])
                except FileNotFoundError:
                    missing.add(tool)
                    raise Invalid(f"{name}: pinned tool missing; run make install-ci", file, "SL-TOOL-002") from None
                if status:
                    message = f"{name} exited {status}" + (f": {detail}" if detail else "")
                    diagnostics.append(Diagnostic("SL-TOOL-001", message, file))
                    if tool != "OSSIE":
                        break
                ran = True
            if ran and len(diagnostics) == previous:
                summaries.append(f"{name}: passed")
        except Invalid as error:
            diagnostics.append(Diagnostic(error.code, str(error), error.file))
        except subprocess.CalledProcessError as error:
            diagnostics.append(Diagnostic("SL-GIT-003", f"{name}: cannot read the merge base: {git_failure(error)}"))
        except OSError as error:
            diagnostics.append(Diagnostic("SL-TOOL-001", f"{name}: {reason(error)}"))
        finally:
            calls.close()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            agents.install(root, check=True, read_file=partial(read_agent_file, root), relative_to=root)
        summaries.append("agents install: passed")
    except Invalid as error:
        diagnostics.append(Diagnostic(error.code, str(error), error.file))
    except (SystemExit, ValueError, OSError) as error:
        diagnostics.append(Diagnostic("SL-TOOL-001", str(error)))
    return diagnostics, summaries
