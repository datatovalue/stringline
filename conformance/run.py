"""Run portable Stringline cases against a CLI on PATH."""
import argparse
import ast
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import time

import yaml


HERE = Path(__file__).resolve().parent
BASES = {"empty": None, "minimal": HERE / "bases/minimal", "commerce": HERE.parent / "examples/commerce"}
LAYERS = set("ownership services context events contracts ontology metrics sinks policies agents".split())
CASE_KEYS = set("description base files history branches estate origin claude_config_dir command commit reviewed unborn layers env modes expect".split())
LIST_KEYS = "absent stderr_contains stderr_absent stdout_contains stdout_absent created".split()
EXPECT_KEYS = {"exit", "diagnostics", "json_subset", "json_exact", "files", "traceback", *LIST_KEYS}
FILE_KEYS = {"contains", "absent", "json_subset", "json_exact"}
DIAG_KEYS = {"code", "path", "field", "severity", "contains"}
BRANCH_NAME = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
TOOL_ENV = {"CEDAR", "VACUUM", "OASDIFF", "DATACONTRACT", "OSSIE"}
FEATURE_ENV = {"STRINGLINE_DEBUG"} | TOOL_ENV


class UnavailableDownloadProxy(BaseHTTPRequestHandler):
    def do_CONNECT(self):
        self.send_response_only(503, "Release download unavailable")
        self.end_headers()


def git(repo, env, *args):
    return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True, stderr=subprocess.PIPE, timeout=60).strip()


def commit(repo, env):
    git(repo, env, "add", "-A")
    git(repo, env, "commit", "-qm", "case snapshot", "--allow-empty")


def local(root, name):
    path = Path(name)
    if path.is_absolute() or not path.parts or any(p.casefold() in {"..", ".git"} for p in path.parts):
        raise ValueError(f"invalid fixture path {name!r}")
    parent = (root / path.parent).resolve()
    if not parent.is_relative_to(root):
        raise ValueError(f"path leaves fixture: {name}")
    return parent / path.name


def overlay(repo, files, source, rev=""):
    for name, value in files.items():
        path = local(repo, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or value is None:
            path.unlink()
        if value is None:
            continue
        if isinstance(value, dict) and value.keys() == {"symlink"}:
            target = value["symlink"]
            if not isinstance(target, str) or Path(target).is_absolute():
                raise ValueError(f"invalid symlink target {target!r}")
            local(repo, posixpath.normpath(str(Path(name).parent / target)))
            path.symlink_to(target)
        elif isinstance(value, dict) and value.keys() == {"from"}:
            fixture = local(source, value["from"]).resolve()
            if not fixture.is_relative_to(source):
                raise ValueError("fixture leaves case")
            path.write_bytes(fixture.read_bytes())
        else:
            path.write_bytes(expand(value, rev).encode())


def materialize(base, repo, env):
    git(repo.parent, env, "init", "-q", "-b", "work", "--template=", repo.name)
    if BASES[base]:
        shutil.copytree(BASES[base], repo, dirs_exist_ok=True, symlinks=True)


def snapshot(repo):
    """Snapshot files, links and directories below repo, excluding .git."""
    state = {}
    for root, dirs, files in repo.walk():
        dirs[:] = [d for d in dirs if d != ".git"]
        state.update((root.relative_to(repo) / d, None) for d in dirs)
        state.update((root.relative_to(repo) / f, os.readlink(root / f) if (root / f).is_symlink()
                      else ((root / f).stat().st_mtime_ns, (root / f).read_bytes())) for f in files)
    return state


def parse_stderr(stderr, sub):
    diagnostics = []
    # argparse may wrap its usage synopsis across several indented lines.
    for line in re.sub(r"(?m)^usage: .*(?:\n[ \t]+.*)*\n?", "", stderr).splitlines():
        if sub == "agents" and line.startswith("agents: "):
            continue
        match = re.fullmatch(r"(?:(warning|note): )?(SL-[A-Z]+-\d{3}) (.*)", line)
        if not match:
            raise ValueError(f"unexpected stderr: {line}")
        severity, code, rest = match.groups()
        location, sep, message = rest.partition(": ")
        file, _, field = location.partition(":")
        if sep and not field and message.startswith(("$", "/")) and ": " in message:
            field, _, message = message.partition(": ")
        diagnostics.append(dict(severity=severity or "error", code=code,
                                file=file if sep and file != "stringline" else None,
                                path=field or None, message=message if sep else rest))
    return diagnostics


def expand(value, rev):
    if isinstance(value, str) and rev:
        return value.replace("@ESTATE_REV@", rev)
    return ([expand(v, rev) for v in value] if isinstance(value, list) else
            {k: expand(v, rev) for k, v in value.items()} if isinstance(value, dict) else value)


def check_json(prefix, spec, data):
    return [f"{prefix}{key} mismatch at {diff}" for key in ("json_subset", "json_exact")
            if key in spec and (diff := subset_diff(spec[key], data, exact=key == "json_exact"))]


def check_files(repo, expect, rev):
    issues = [f"missing output file {name}" for name in expect.get("created", []) if not local(repo, name).is_file()]
    for name, raw in expect.get("files", {}).items():
        path, spec = local(repo, name), expand(raw, rev)
        if spec is None:
            issues.extend([f"file unexpectedly exists: {name}"] if os.path.lexists(path) else [])
        elif not path.is_file() or path.is_symlink():
            issues.append(f"missing output file {name}")
        else:
            text = path.read_bytes().decode("utf-8")
            if isinstance(spec, str):
                if text != spec:
                    issues.append(f"file {name}: content mismatch (expected {spec!r}, got {text!r})")
                continue
            issues.extend(f"file {name}: missing {s!r}" for s in spec.get("contains", []) if s not in text)
            issues.extend(f"file {name}: unexpectedly contains {s!r}" for s in spec.get("absent", []) if s in text)
            if spec.keys() & {"json_subset", "json_exact"}:
                load = yaml.safe_load if path.suffix in {".yaml", ".yml"} else json.loads
                try:
                    issues.extend(check_json(f"file {name}: ", spec, load(text)))
                except (ValueError, yaml.YAMLError) as error:
                    issues.append(f"file {name}: {error}")
    return issues


def execute(case, source, tmp, cli):
    env = ({k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "CLAUDE_CONFIG_DIR"}
           | dict(HOME=str(tmp), LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                  GIT_AUTHOR_DATE="2026-01-01T01:00:00+01:00", GIT_COMMITTER_DATE="2026-01-01T01:00:00+01:00",
                  GIT_AUTHOR_NAME="Acme", GIT_COMMITTER_NAME="Acme", GIT_AUTHOR_EMAIL="case@acme.example",
                  GIT_COMMITTER_EMAIL="case@acme.example", SCHEMA_CHANGE_REVIEWED=str(int(case.get("reviewed", False)))))
    repo = tmp / "repo"
    materialize(case["base"], repo, env)
    if "origin" in case:
        git(repo, env, "remote", "add", "--", "origin", case["origin"])
    if "claude_config_dir" in case:
        env["CLAUDE_CONFIG_DIR"] = str(local(tmp, case["claude_config_dir"]))
    if not case.get("unborn"):
        commit(repo, env)
    if "history" in case:
        overlay(repo, case["history"], source)
        commit(repo, env)
    for ref, files in case.get("branches", {}).items():
        git(repo, env, "checkout", "-q", "-b", ref, "work")
        overlay(repo, files, source)
        commit(repo, env)
        git(repo, env, "checkout", "-q", "work")
    rev = ""
    if "estate" in case:
        estate = tmp / "estate"
        materialize("commerce", estate, env)
        overlay(estate, case["estate"], source)
        commit(estate, env)
        rev = git(estate, env, "rev-parse", "HEAD")
    overlay(repo, case.get("files", {}), source, rev)
    command = shlex.split(case.get("command", "check"))
    sub = next(iter(command[2:] if command[:1] == ["--root"] else command), "")
    if (sub not in {"check", "index", "sync", "export", "init", "agents"}
            and command not in (["selftest"], ["install-tools", "--help"], ["install-tools", "--estate"])):
        raise ValueError(f"unknown command {command}")
    if any(Path(v).is_absolute() or ".." in Path(v).parts for arg in command[1:] for v in (arg.split("=", 1)[-1],)):
        raise ValueError(f"command path leaves repository: {command}")
    if sub == "sync" and command not in (["sync"], ["sync", "--check"]):
        raise ValueError("use sync or sync --check (the runner supplies a local clone)")
    if sub == "agents" and (command[1:2] != ["install"] or not ({"--repo", "--global"} & set(command))):
        raise ValueError("use agents install --repo or --global")
    if case.get("commit"):
        commit(repo, env)
    if sub == "sync":
        command += ["--from", "estate=../estate"]
    traceback = case["expect"].get("traceback", False)
    json_check = sub == "check" and not traceback and not case["expect"].keys() & {"stdout_contains", "stdout_absent"}
    if json_check:
        command.append("--json")

    cli_env = {k: v for k, v in env.items() if k not in FEATURE_ENV} | case.get("env", {})

    for tool in case.get("env", {}).keys() & TOOL_ENV:
        # Cases select a runner-owned stand-in, never an arbitrary executable.
        stub = tmp / tool
        behaviour = cli_env[tool]
        if behaviour != "missing":
            output = f"simulated-{tool}-output"
            unchanged = ""
            if tool == "DATACONTRACT" and behaviour == "fail":
                output = json.dumps({"entries": [{"level": "error", "message": output}], "is_breaking": True}, indent=2)
                unchanged = 'cmp -s "$3" "$4" && exit 0\n'
            status = {"pass": 0, "fail": 1, "error": 2}[behaviour]
            stub.write_text(f"#!/bin/sh\n{unchanged}printf '%s\\n' {shlex.quote(output)}\nexit {status}\n")
            stub.chmod(0o755)
        cli_env[tool] = str(stub)

    def invoke():
        originals = {}
        try:
            for name, mode in case.get("modes", {}).items():
                path = local(repo, name)
                if path.is_symlink():
                    raise ValueError(f"cannot chmod fixture symlink: {name}")
                originals[path] = path.stat().st_mode & 0o777
                path.chmod(int(mode, 8))
            if command == ["install-tools", "--estate"]:
                # Reject the HTTPS tunnel locally without reaching release servers.
                with HTTPServer(("127.0.0.1", 0), UnavailableDownloadProxy) as proxy, ThreadPoolExecutor(1) as pool:
                    isolated = {key: value for key, value in cli_env.items() if not key.lower().endswith("_proxy")}
                    isolated.update(https_proxy=f"http://127.0.0.1:{proxy.server_port}", no_proxy="")
                    isolated.update({f"{tool}_DIR": str(tmp / "bin") for tool in ("CEDAR", "OASDIFF", "VACUUM")})
                    pool.submit(proxy.serve_forever)
                    try:
                        result = subprocess.run([cli, *command], cwd=repo, env=isolated, text=True,
                                                capture_output=True, timeout=60)
                    finally:
                        proxy.shutdown()
            else:
                result = subprocess.run([cli, *command], cwd=repo, env=cli_env, text=True, capture_output=True, timeout=60)
        finally:
            for path, mode in reversed(originals.items()):
                path.chmod(mode)
        if len(result.stdout.encode()) + len(result.stderr.encode()) > 1_000_000:
            raise ValueError("CLI output exceeded 1 MB")
        if traceback and "Traceback (most recent call last)" not in result.stderr:
            raise ValueError("expected a CLI traceback on stderr")
        if not traceback and "Traceback (most recent call last)" in result.stderr + result.stdout:
            raise ValueError("CLI traceback: " + result.stderr[-1000:])
        return result

    outputs = tmp if sub == "agents" and "--global" in command else repo
    before = snapshot(outputs) if "--check" in command or sub in {"sync", "export"} else None
    result = invoke()
    if before is not None and ("--check" in command or result.returncode) and before != snapshot(outputs):
        raise ValueError("read-only or failed command changed files")
    if sub in {"init", "agents"} and "--check" not in command and result.returncode == 0:
        installed = snapshot(outputs)
        if (again := invoke()).returncode or installed != snapshot(outputs):
            raise ValueError(f"second install failed or changed files: {again.stderr}")
    obj = {"stdout": result.stdout, "stderr": result.stderr}
    file_issues = check_files(outputs, case["expect"], rev)
    if traceback:
        return result, [], obj, file_issues
    index = sub == "index" and "--cedar" not in command
    if json_check or index or (sub == "index" and result.stdout.strip()):
        obj = json.loads(result.stdout)
    diagnostics = obj if json_check else obj["diagnostics"] if index else parse_stderr(result.stderr, sub)
    return result, diagnostics, obj, file_issues


def subset_diff(want, got, path="$", exact=False):
    if isinstance(want, (dict, list)) and not isinstance(got, type(want)):
        return f"{path}: expected {type(want).__name__}, got {type(got).__name__}"
    if isinstance(want, dict):
        for k, v in want.items():
            if k not in got:
                return f"{path}: missing key {k!r}"
            if diff := subset_diff(v, got[k], f"{path}.{k}", exact):
                return diff
        if exact and (extra := sorted(got.keys() - want.keys())):
            return f"{path}: unexpected keys {extra!r}"
        return None
    if isinstance(want, list):
        if exact and len(got) != len(want):
            return f"{path}: expected {len(want)} items, got {len(got)}"
        candidates = [{i for i, item in enumerate(got) if subset_diff(value, item, exact=exact) is None} for value in want]
        if (miss := next((wi for wi, m in enumerate(candidates) if not m), None)) is not None:
            return f"{path}[{miss}]: no matching item for {json.dumps(want[miss])}"

        def distinct(i, used):
            return i == len(want) or any(distinct(i + 1, used | {j}) for j in candidates[i] - used)

        return None if distinct(0, set()) else f"{path}: list items cannot all match distinctly"
    return None if type(want) is type(got) and want == got else f"{path}: expected {want!r}, got {got!r}"


def fmt_diag(prefix, severity, code, path, field, tail=""):
    return f"{prefix} {'' if severity == 'error' else severity + ': '}{code} {'null' if path is None else path} {field or ''} {tail}".rstrip()


def compare(expect, result, diagnostics, obj, file_issues):
    issues = [f"exit: expected {expect['exit']}, actual {result.returncode}"] if expect["exit"] != result.returncode else []
    if not isinstance(diagnostics, list) or any(not isinstance(a, dict) or not {"code", "file", "path", "message", "severity"} <= a.keys()
                                              or a.get("severity") not in {"error", "warning", "note"} for a in diagnostics):
        return issues + ["malformed diagnostic output"]

    def matches(d, a):
        return (a["code"] == d["code"] and a["file"] == d["path"] and a["path"] == d.get("field")
                and a["severity"] == d.get("severity", "error") and d.get("contains", "") in a["message"])

    wanted, remaining = expect["diagnostics"], list(diagnostics)
    for d in sorted(wanted, key=lambda item: len(item.get("contains", "")), reverse=True):
        match = next((a for a in remaining if matches(d, a)), None)
        if match is None:
            issues.append(fmt_diag("-", d.get("severity", "error"), d["code"], d["path"], d.get("field"), d.get("contains", "")))
        else:
            remaining.remove(match)
    for a in remaining:
        if a["severity"] == "error" or any(matches(d, a) for d in wanted):
            issues.append(fmt_diag("+", a["severity"], a["code"], a["file"], a["path"], a["message"]))
    for item in expect.get("absent", []):
        sev, _, code = item.rpartition(":")
        issues.extend(fmt_diag("!", a["severity"], a["code"], a["file"], a["path"], a["message"])
                      for a in diagnostics if a["code"] == code and (not sev or a["severity"] == sev))
    issues.extend(check_json("", expect, obj))
    for stream in ("stdout", "stderr"):
        issues.extend(f"{stream} missing {s!r}" for s in expect.get(f"{stream}_contains", []) if s not in getattr(result, stream))
        issues.extend(f"{stream} unexpectedly contains {s!r}" for s in expect.get(f"{stream}_absent", []) if s in getattr(result, stream))
    return issues + file_issues


class CaseLoader(yaml.SafeLoader):
    def compose_mapping_node(self, anchor):
        # Check literal keys before PyYAML expands merges.
        node, seen = super().compose_mapping_node(anchor), set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                if (token := (key.tag, key.value)) in seen:
                    raise yaml.constructor.ConstructorError(None, None, "duplicate mapping key", key.start_mark)
                seen.add(token)
        return node


def read_yaml(path, parser):
    try:
        return yaml.load(path.read_text(), Loader=CaseLoader)
    except yaml.YAMLError as error:
        parser.error(f"{path.relative_to(HERE)}: {error}")


def validate_case(name, case, parser):
    def need(ok, msg):
        if not ok:
            parser.error(f"{name}: {msg}")

    str_list = lambda values: isinstance(values, list) and all(isinstance(v, str) and v for v in values)

    need(isinstance(case, dict), "case.yaml must be a mapping")
    need(not (extra := case.keys() - CASE_KEYS), f"unknown keys {sorted(extra)}")
    need(case.get("base") in BASES, f"base must be one of {sorted(BASES)}")
    need(isinstance(case.get("description"), str) and len(case["description"].splitlines()) == 1, "description must be one line")
    need(not (bad := set(case.get("layers", [])) - LAYERS), f"unknown layers {sorted(bad)}")
    env = case.get("env", {})
    need(isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) and "\0" not in v
                                      for k, v in env.items()),
         "env must map environment variable names to strings")
    need(not (unsupported := env.keys() - FEATURE_ENV), f"unsupported env keys: {sorted(unsupported)}")
    need(all(env[key] in {"pass", "fail", "error", "missing"} for key in env.keys() & TOOL_ENV),
         "tool env values must be pass, fail, error or missing")
    modes = case.get("modes", {})
    need(isinstance(modes, dict) and all(isinstance(name, str) and isinstance(mode, str)
         and re.fullmatch(r"[0-7]{3}", mode) for name, mode in modes.items()), "modes must map paths to quoted octal modes")
    if "branches" in case:
        branches = case["branches"]
        need(not case.get("unborn"), "branches cannot be used with unborn")
        need(isinstance(branches, dict) and branches, "branches must be a non-empty mapping of branch names to file overlays")
        for ref, files in branches.items():
            need(isinstance(ref, str) and ref not in {"HEAD", "work"} and ".." not in ref and BRANCH_NAME.fullmatch(ref),
                 f"invalid branch name {ref!r}")
            need(isinstance(files, dict), f"branches.{ref} must be a mapping of files")
    expect = case.get("expect")
    need(isinstance(expect, dict) and not (expect.keys() - EXPECT_KEYS), "invalid expect keys")
    need(type(expect.get("exit")) is int and expect["exit"] in (0, 1, 2), "expect.exit must be 0, 1 or 2")
    need(isinstance(expect.get("diagnostics"), list), "expect.diagnostics must be a list")
    need(type(expect.get("traceback", False)) is bool, "expect.traceback must be a boolean")
    if expect.get("traceback"):
        need(expect["exit"] != 0 and not expect["diagnostics"], "expect.traceback needs a failing exit and no diagnostics")
    for d in expect["diagnostics"]:
        need(isinstance(d, dict) and not (d.keys() - DIAG_KEYS) and "code" in d and "path" in d,
             f"invalid diagnostic expectation {d!r}")
        need("contains" not in d or (isinstance(d["contains"], str) and d["contains"]), "contains must be a non-empty string")
        need(d.get("severity", "error") in {"error", "warning", "note"}, f"invalid severity {d.get('severity')!r}")
    for key in LIST_KEYS:
        need(str_list(expect.get(key, [])), f"expect.{key} must be a list of non-empty strings")
    need(all(not (sev := item.rpartition(":")[0]) or sev in {"error", "warning", "note"} for item in expect.get("absent", [])),
         "invalid severity in absent")
    if "files" in expect:
        need(isinstance(expect["files"], dict), "expect.files must be a mapping")
        for path, spec in expect["files"].items():
            need(isinstance(path, str) and path, f"invalid file expectation path {path!r}")
            need(spec is None or isinstance(spec, str) or (isinstance(spec, dict) and spec and not (spec.keys() - FILE_KEYS)
                 and all(str_list(spec.get(k, [])) for k in ("contains", "absent"))), f"invalid file expectation for {path!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("-k", "--area", "--code", "--actual"):
        parser.add_argument(flag)
    args = parser.parse_args()
    cli = shutil.which(os.getenv("STRINGLINE_CLI", "stringline")) or parser.error("stringline CLI missing (run with uv run)")
    cli, start = str(Path(cli).absolute()), time.monotonic()
    cases, covered, absent_codes, layers = {}, set(), set(), set()
    for path in sorted((HERE / "cases").glob("*/*/case.yaml")):
        name = path.parent.relative_to(HERE / "cases").as_posix()
        case = read_yaml(path, parser)
        validate_case(name, case, parser)
        codes = {d["code"] for d in case["expect"]["diagnostics"]}
        covered.update(codes)
        absent_codes.update(item.rpartition(":")[2] for item in case["expect"].get("absent", []))
        if name.startswith("valid/") and case["expect"]["exit"] == 0:
            layers.update(case.get("layers", []))
        if (not args.k or args.k in name) and (not args.area or args.area == name.split("/")[0]) and (
            not args.code or args.code in codes) and (not args.actual or args.actual in (name, path.parent.name)):
            if case.get("modes") and os.geteuid() == 0:
                print(f"{name}: skipped (mode restrictions require a non-root user)")
                continue
            cases[name] = (case, path.parent)
    if not cases or (args.actual and len(cases) != 1):
        parser.error("select an existing case (a unique case for --actual)")

    def test(name):
        case, source = cases[name]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                result, diagnostics, obj, file_issues = execute(case, source, Path(tmp).resolve(), cli)
                if args.actual:
                    print(json.dumps({"exit": result.returncode, "output": obj}, indent=2))
                return compare(case["expect"], result, diagnostics, obj, file_issues)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
            return [str(error)]

    if full_run := not any(vars(args).values()):
        exempt = read_yaml(HERE / "uncovered.yaml", parser) or {}
        if not isinstance(exempt, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip()
                                                   and len(v.splitlines()) == 1 for k, v in exempt.items()):
            parser.error("uncovered.yaml needs a mapping of codes to one-line reasons")

    failures = 0
    with ThreadPoolExecutor(max_workers=min(12, os.cpu_count() or 1)) as pool:
        for name, issues in zip(cases, pool.map(test, cases)):
            if issues:
                detail = "\n  ".join(issues).encode()
                print(name + "\n  " + detail[:4000].decode(errors="ignore") +
                      ("\n  … diff truncated; inspect --actual" if len(detail) > 4000 else ""))
                failures += 1
    counts = Counter(name.split("/")[0] for name in cases)
    if full_run:
        tree = ast.parse((HERE.parent / "src/stringline/diagnostics.py").read_text())
        all_codes = set(next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                             and any(isinstance(t, ast.Name) and t.id == "CODES" for t in n.targets)))
        for label, missing in (("codes", all_codes - covered - exempt.keys()),
                               ("unknown codes", (covered | absent_codes) - all_codes),
                               ("invalid exemptions", {k for k in exempt if k in covered or k not in all_codes}),
                               ("layers", LAYERS - layers)):
            if missing:
                print(label + ": " + ", ".join(sorted(missing)))
                failures += 1
        print("Area   Cases  Codes covered")
        for area in sorted(counts.keys() | {c.split("-")[1].lower() for c in all_codes}):
            family = {c for c in all_codes if c.startswith(f"SL-{area.upper()}-")}
            print(f"{area:<7}{counts[area]:>5}  {f'{len(family & covered)}/{len(family)}' if family else '—'}")
        print(f"{len(covered & all_codes)}/{len(all_codes)} codes")
    print(f"{len(cases)} cases, {failures} failures, {time.monotonic()-start:.1f}s")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
