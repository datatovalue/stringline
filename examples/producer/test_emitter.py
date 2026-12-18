"""Validate the producer's JSON output against the schema exported by make producer."""
import json
from pathlib import Path
import subprocess
import sys

from jsonschema import Draft202012Validator


if __name__ == "__main__":
    schema = Path(sys.argv[1]) / "stringline/events/commerce/order.placed.v1.schema.json"
    payload = subprocess.check_output([sys.executable, Path(__file__).with_name("emit.py")])
    Draft202012Validator(json.loads(schema.read_bytes()),
                         format_checker=Draft202012Validator.FORMAT_CHECKER).validate(json.loads(payload))
