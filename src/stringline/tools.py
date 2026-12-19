"""Install the release binaries used by full checks."""
from contextlib import ExitStack
import hashlib
from http.client import HTTPException
import os
from pathlib import Path
import platform
import shutil
import tarfile
from tempfile import TemporaryDirectory
import urllib.request

from .diagnostics import Invalid, reason


CEDAR = "4.15.0"
OASDIFF = "1.43.0"
VACUUM = "0.43.2"
RELEASES = {
    "cedar": (
        f"https://github.com/cedar-policy/cedar/releases/download/cedar-policy-cli-v{CEDAR}/cedar-policy-cli-{{target}}.tar.xz",
        "cedar-policy-cli-{target}/cedar",
        {
            ("Linux", "x86_64"): ("x86_64-unknown-linux-gnu", "befc810b9527bfd97813bf061c45958dccf2ce6c8496ad725eab14a472c30a3c"),
            ("Linux", "aarch64"): ("aarch64-unknown-linux-gnu", "0ded3c89d48ce36fa2f5de7059bba7cc0da7c9515ec2fa4ac40f22ba4fc96cc4"),
            ("Darwin", "arm64"): ("aarch64-apple-darwin", "bc21bec866f6ed91392ee0642f7834db98417e0d5b96149b320e5e4aa9880282"),
            ("Darwin", "x86_64"): ("x86_64-apple-darwin", "c5fb119b3c24f374c7748ef817e453324851e81093bc9410148c299ca8a48ae1"),
        },
    ),
    "oasdiff": (
        f"https://github.com/oasdiff/oasdiff/releases/download/v{OASDIFF}/oasdiff_{OASDIFF}_{{target}}.tar.gz",
        "oasdiff",
        {
            ("Linux", "x86_64"): ("linux_amd64", "bbea2c3c731e5f68fca65d459a239cc8cd55b2e9a0b67322c001c0c2d1ffb4c5"),
            ("Linux", "aarch64"): ("linux_arm64", "486ec62e9bbd2c8e4f4223c873f5bac8348440bfb25e8c0b3cb8046e25745817"),
            ("Darwin", "arm64"): ("darwin_all", "fa712c8034ed9acef1c38c14210369e1e5713ba7d9baadc2a94bf95a99973455"),
            ("Darwin", "x86_64"): ("darwin_all", "fa712c8034ed9acef1c38c14210369e1e5713ba7d9baadc2a94bf95a99973455"),
        },
    ),
    "vacuum": (
        f"https://github.com/daveshanley/vacuum/releases/download/v{VACUUM}/vacuum_{VACUUM}_{{target}}.tar.gz",
        "vacuum",
        {
            ("Linux", "x86_64"): ("linux_x86_64", "254ddc2bdf7a410d5db4956dcbba5c916bf14d6897d9788938de6d7ea2f8e2e9"),
            ("Linux", "aarch64"): ("linux_arm64", "d78293cd4cc4a0aa63d3cb17ecb43b7d1c51870f880588206ed3f1c3c1711150"),
            ("Darwin", "arm64"): ("darwin_arm64", "6d72c950fc2e66002b8c8d2ecd99e4cb65caf4a0abcd8c01ecc30b0fc8dac279"),
            ("Darwin", "x86_64"): ("darwin_x86_64", "0ff41193a3da000c8e4fa8d77b8e0e1546e768265529c6836e28603e0c6c8b5a"),
        },
    ),
}


def bin_path(root, name):
    directory = os.getenv(f"{name.upper()}_DIR")
    directory = Path(directory).expanduser() if directory else Path.home() / ".local/bin"
    return root / directory / name


def binary_command(root, name):
    path = bin_path(root, name)
    if os.getenv(f"{name.upper()}_DIR") or path.is_file():
        return [path]
    # Existing estates may provide the tools on PATH.
    return [name]


def stage_binary(archive, url, expected, member, binary):
    try:
        with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as target:
            # HTTPResponse starts with the parsed Content-Length for fixed-length bodies.
            content_length = getattr(response, "length", None)
            shutil.copyfileobj(response, target)
            if content_length is not None and (missing := content_length - target.tell()) > 0:
                raise Invalid(f"{binary.name}: {url}: incomplete download ({missing} bytes missing)", code="SL-TOOL-002")
    except (OSError, HTTPException) as error:
        detail = getattr(error, "strerror", None) or str(error) or type(error).__name__
        raise Invalid(f"{binary.name}: {url}: {detail}", code="SL-TOOL-002") from None
    with archive.open("rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    if actual != expected:
        raise Invalid(f"{binary.name}: SHA-256 mismatch (expected {expected}, got {actual})", code="SL-TOOL-002")
    with tarfile.open(archive, "r:*") as bundle:
        entry = bundle.getmember(member)
        if not entry.isfile():
            raise Invalid(f"{binary.name}: release member is not a regular file", code="SL-TOOL-002")
        with bundle.extractfile(entry) as source, binary.open("wb") as target:
            shutil.copyfileobj(source, target)
    binary.chmod(0o755)


def install_tools(names=tuple(RELEASES)):
    if not names:
        return
    name = names[0]
    try:
        # install-tools accepts paths relative to its caller, including with --estate.
        root = Path.cwd()
        system = (platform.system(), platform.machine())
        with TemporaryDirectory(prefix="stringline-tools-") as directory, ExitStack() as staging:
            scratch = Path(directory)
            for name in names:
                url, member, targets = RELEASES[name]
                if system not in targets:
                    raise Invalid(f"{name}: no release for {' '.join(system)}", code="SL-TOOL-002")
                target, digest = targets[system]
                stage_binary(scratch / "release", url.format(target=target), digest,
                             member.format(target=target), scratch / name)

            # Verify the entire set before touching any destination. Each replacement
            # is performed on the destination filesystem so readers see a whole binary.
            installs = {}
            for name in names:
                dest = bin_path(root, name)
                if dest.is_dir():
                    raise Invalid(f"{name}: install destination is a directory", code="SL-TOOL-002")
                dest.parent.mkdir(parents=True, exist_ok=True)
                pending = Path(staging.enter_context(TemporaryDirectory(prefix=".stringline-", dir=dest.parent))) / name
                shutil.copy2(scratch / name, pending)
                installs[name] = (pending, dest)
            for name, (pending, dest) in installs.items():
                pending.replace(dest)
    except (OSError, RuntimeError) as error:
        detail = reason(error) if isinstance(error, OSError) else str(error)
        raise Invalid(f"{name}: {detail}", code="SL-TOOL-002") from None
    except (EOFError, KeyError, tarfile.TarError):
        raise Invalid(f"{name}: invalid release archive", code="SL-TOOL-002") from None
