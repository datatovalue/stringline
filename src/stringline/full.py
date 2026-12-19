"""Run the pinned estate validators against the same working tree and base as the core."""
import contextlib
from functools import partial
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile

import yaml

from . import __version__, agents
from .checker import WORKFLOW, git, hidden
from .diagnostics import Diagnostic, Invalid, SchemaLoader, git_failure, reason
from .federation import read_file
from .tools import binary_command

OUTPUT_LIMIT = 64 * 1024
CONTRACT_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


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


def input_paths(root, layer, pattern, *, nested=False):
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
    return [path.relative_to(root) for directory in directories for path in listdir(directory)
            if path.match(pattern)]


def inputs(root, layer, pattern, *, nested=False):
    return [inside(root, path) for path in input_paths(root, layer, pattern, nested=nested)]


def vacuum(root, data):
    apis = inputs(root, "services", "openapi.yaml", nested=True)
    if apis:
        yield ["lint", "-d", "-b", "-r", data / "vacuum.ruleset.yaml", *apis], None


def estate_binaries(root):
    policies = ("cedar",) if inputs(root, "policies", "*.cedar") else ()
    apis = ("oasdiff", "vacuum") if inputs(root, "services", "openapi.yaml", nested=True) else ()
    return policies + apis


def contract_metadata(path):
    try:
        doc = yaml.load(path.read_text(), Loader=SchemaLoader)
    except (UnicodeError, yaml.YAMLError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def version_text(version):
    return json.dumps(version) if isinstance(version, str) else "<unavailable>"


def contract_breaking(file, before, after, detail, reviewed):
    old = contract_metadata(before).get("version")
    new = contract_metadata(after).get("version")
    old_match = CONTRACT_VERSION.fullmatch(old) if isinstance(old, str) else None
    new_match = CONTRACT_VERSION.fullmatch(new) if isinstance(new, str) else None
    # Compare decimal majors numerically, including majors too large for int().
    bumped = False
    if old_match and new_match:
        left, right = old_match[1], new_match[1]
        bumped = (len(right), right) > (len(left), left)
    accepted = reviewed and bumped
    detail = " ".join(line.strip() for line in detail.splitlines())
    message = f"breaking contract change ({version_text(old)} -> {version_text(new)}): {detail}"
    rule = ("accepted by schema-change-reviewed" if accepted else
            "requires a higher version major and schema-change-reviewed")
    return Diagnostic("SL-EVO-012", f"{message}; {rule}", file, severity="note" if accepted else "error")


def reported_breaking(detail):
    # uvx can report package installation before the JSON on a fresh machine.
    # An execution failure can also exit 1, but has no breaking report.
    start = re.search(r"(?m)^\{", detail)
    if not start:
        return False
    try:
        report = json.loads(detail[start.start():])
    except (ValueError, RecursionError):
        return False
    return report.get("is_breaking") is True


def breaking(root, base, layer, diagnostics, reviewed):
    if not base:
        return
    api = layer == "services"
    pattern = "openapi.yaml" if api else "*.odcs.yaml"
    listed = git("ls-tree", "-r", "-z", "--name-only", base, "--", layer, text=False, root=root)
    for entry in listed.split(b"\0"):
        path = Path(os.fsdecode(entry))
        if len(path.parts) != 3 or hidden(path) or not path.match(pattern):
            continue
        exists = os.path.lexists(root / path)
        revision = f"{base}:./{path}"
        if api and not exists:
            diagnostics.append(Diagnostic("SL-TOOL-001", f"Removed API: {path}", str(path)))
            continue
        try:
            current = inside(root, path) if exists else None
        except Invalid as error:
            diagnostics.append(Diagnostic(error.code, str(error), error.file))
            continue
        if api:
            yield ["breaking", revision, current, "--fail-on", "WARN", "--allow-external-refs=false", "--fetch=false"], str(path)
        else:
            with tempfile.TemporaryDirectory() as directory:
                previous = Path(directory) / "merge-base.odcs.yaml"
                with previous.open("wb") as stream:
                    subprocess.run(["git", "-C", root, "show", revision], cwd=root, stdout=stream, stderr=subprocess.PIPE, check=True,
                                   text=True, env=os.environ | {"LC_ALL": "C"})
                if current is None:
                    old = contract_metadata(previous)
                    accepted = old.get("status") == "retired" and reviewed
                    rule = ("accepted by schema-change-reviewed" if accepted else
                            "requires retired status at the merge base and schema-change-reviewed")
                    message = f"contract removed ({version_text(old.get('version'))} -> removed); {rule}"
                    diagnostics.append(Diagnostic("SL-EVO-013", message, str(path),
                                                  severity="note" if accepted else "error"))
                    continue
                # The tool and the review check read the same bytes even if an editor saves during the diff.
                snapshot = Path(directory) / "working-tree.odcs.yaml"
                try:
                    shutil.copyfile(current, snapshot)
                except OSError as error:
                    diagnostics.append(Diagnostic("SL-TOOL-001", f"datacontract breaking: {reason(error)}", str(path)))
                    continue
                yield ["breaking", "--no-inline-references", previous, snapshot, "--output-format", "json"], str(path)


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


def cedar(root, action, diagnostics):
    paths = input_paths(root, "policies", "*.cedar")
    if not paths:
        return
    args = (["validate", "--schema", inside(root, Path("policies/schema.cedarschema"))] if action == "validate"
            else ["format", "--check"])
    for path in paths:
        try:
            policy = inside(root, path)
        except Invalid as error:
            diagnostics.append(Diagnostic(error.code, str(error), error.file))
            continue
        yield [*args, "--policies", policy], str(policy.relative_to(root))


def read_agent_file(root, target, name):
    # The estate owns AGENTS.md. Managed skills can live in a shared directory.
    if name == Path("AGENTS.md") and os.path.lexists(target):
        target = inside(root, name)
    return agents.read(target, name)


def run_tool(root, command, *, contract=False):
    """Bound displayed output. Keep the complete contract report for the breaking decision."""
    breaking_report = False
    with (tempfile.TemporaryFile() if contract else contextlib.nullcontext()) as report:
        output = bytearray()
        truncated = False
        with subprocess.Popen(command, cwd=root, stdout=report if contract else subprocess.PIPE, stderr=subprocess.STDOUT,
                              env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}) as child:
            if not contract:
                while chunk := child.stdout.read(65536):
                    room = OUTPUT_LIMIT - len(output)
                    output.extend(chunk[:room])
                    truncated |= len(chunk) > room
            status = child.wait()
        if not status:
            return status, "", False
        if contract:
            report.seek(0)
            if status == 1:
                breaking_report = reported_breaking(report.read().decode("utf-8", "replace"))
                report.seek(0)
            output = report.read(OUTPUT_LIMIT + 1)
            truncated = len(output) > OUTPUT_LIMIT
            output = output[:OUTPUT_LIMIT]
    detail = output.decode("utf-8", "replace").strip()
    # JSON escapes can expand binary or non-ASCII output. Budget the serialized
    # characters, including the truncation notice, so text and JSON both fit.
    if not truncated and len(json.dumps(detail)) - 2 <= OUTPUT_LIMIT:
        return status, detail, breaking_report
    marker = " [output truncated]"
    low, high = 0, len(detail)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(detail[:middle])) - 2 <= OUTPUT_LIMIT - len(marker):
            low = middle
        else:
            high = middle - 1
    return status, (detail[:low] + marker).lstrip(), breaking_report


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


def template_drift(root, expected):
    for path, content in expected.items():
        file = os.path.relpath(path, root)
        workflow = path.match(WORKFLOW)
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                state = "is not a regular file"
            elif path.read_bytes().replace(b"\r\n", b"\n") == content.replace(b"\r\n", b"\n"):
                continue
            else:
                state = f"differs from Stringline {__version__}"
        except FileNotFoundError:
            state = "is missing"
        except OSError as error:
            state = reason(error)
        file_root = path.parents[2] if workflow else root
        hint = ("update the symlink's source or replace the link" if agents.link_below(file_root, path.relative_to(file_root))
                else "run `stringline init --update` and review the diff")
        yield Diagnostic("SL-TPL-002" if workflow else "SL-TPL-001", f"{state}; {hint}", file,
                         severity="warning" if workflow else "error")


def full_check(root, base, data, documents, *, expected, reviewed):
    drift = list(template_drift(root, expected))
    diagnostics, summaries, missing = list(drift), [], set()
    datacontract = (data / "datacontract-requirements.in").read_text(encoding="utf-8").strip()
    uvx = ["uvx", "--isolated", "--python", ">=3.12"]
    for name, tool, default, calls in (
        ("vacuum", "VACUUM", "vacuum", vacuum(root, data)),
        ("oasdiff breaking", "OASDIFF", "oasdiff", breaking(root, base, "services", diagnostics, reviewed)),
        ("datacontract breaking", "DATACONTRACT",
         [*uvx, "-c", data / "datacontract-requirements.txt", "--from", datacontract, "datacontract"],
         breaking(root, base, "contracts", diagnostics, reviewed)),
        ("ossie", "OSSIE", [*uvx, "--with-requirements", data / "ossie-requirements.txt", "python"],
         semantic(data, documents)),
        ("cedar validate", "CEDAR", "cedar", cedar(root, "validate", diagnostics)),
        ("cedar format", "CEDAR", "cedar", cedar(root, "format", diagnostics)),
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
                    status, detail, breaking_report = run_tool(root, [*command, *args], contract=tool == "DATACONTRACT")
                except FileNotFoundError:
                    missing.add(tool)
                    raise Invalid(f"{name}: pinned tool missing; run make install-ci", file, "SL-TOOL-002") from None
                if breaking_report:
                    diagnostics.append(contract_breaking(file, args[2], args[3], detail, reviewed))
                elif status:
                    message = f"{name} exited {status}" + (f": {detail}" if detail else "")
                    diagnostics.append(Diagnostic("SL-TOOL-001", message, file))
                ran = True
            if ran and not any(d.severity == "error" for d in diagnostics[previous:]):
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
            agents.install(root, check=True, skill_files=False, read_file=partial(read_agent_file, root), relative_to=root)
        if not any(Path(d.file).name == agents.SKILL.name for d in drift):
            summaries.append("agents install: passed")
    except Invalid as error:
        diagnostics.append(Diagnostic(error.code, str(error), error.file))
    except (SystemExit, ValueError, OSError) as error:
        diagnostics.append(Diagnostic("SL-TOOL-001", str(error)))
    return diagnostics, summaries
