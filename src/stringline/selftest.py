"""Replay each negative fixture through the real checker against HEAD."""
from pathlib import Path
import sys

import yaml

from .diagnostics import Diagnostic
from .event_schema import compatibility


def run(check, base, tests):
    """Run the fixtures in tests against the estate in the current directory."""
    cases = sorted(tests.glob("*.yaml"))
    if not cases:
        sys.exit(f"{tests}: no fixtures to replay")
    for path in cases:
        case = yaml.safe_load(path.read_text())
        if "schema_diff" in case:
            old, new = case["schema_diff"]

            def diff(reviewed):
                changes = []
                compatibility(old, new, "", lambda where, message, review=False: changes.append(
                    Diagnostic("SL-EVO-002" if review else "SL-EVO-001", message, "schema", where or None)), reviewed)
                return changes

            errors = diff(reviewed=False)
            remaining = diff(reviewed=True) if case.get("review_accepts") else []
            if remaining:
                sys.exit(f"{path}: reviewed case still fails: {[str(d) for d in remaining]}")
        else:
            target = Path(case["file"])
            before, after = case["replace"]
            original = target.read_text()
            if before not in original:
                sys.exit(f"{path}: fixture edit no longer applies")
            extra = Path(case["extra_event"]) if "extra_event" in case else None
            edits = {extra or target: original.replace(before, after, 1)}
            if extra:
                edits[extra] = edits[extra].replace("commerce.order.placed", "shipping.order.completed")

            def read(file):
                return edits[file] if file in edits else file.read_text()

            errors, *_ = check(base, read, extra_events=[extra] if extra else [])
        errors = [str(d) for d in errors if d.severity == "error"]
        match = next((error for error in errors if case["expect"] in error), None)
        if not match:
            sys.exit(f"{path}: expected {case['expect']!r}, got {errors}")
        print(f"PASS {path.stem}: {match}")
