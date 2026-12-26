"""What the checker reports: diagnostics with stable codes, and the exception for unreadable declarations."""
from dataclasses import dataclass
import re

import yaml
from yaml.reader import ReaderError

# Stable codes, SL-<AREA>-NNN. A code keeps its meaning once released; retire it rather than reuse it.
CODES = {
    "SL-CLI-001": "the command line or the estate directory cannot be used",
    "SL-CLI-002": "an unexpected failure stopped the run",
    "SL-TOOL-001": "a validator failed",
    "SL-TOOL-002": "a pinned tool is missing or could not be installed",
    "SL-TPL-001": "an estate Makefile, skill or exact release pin differs from the template",
    "SL-TPL-002": "an estate workflow differs from the template",
    "SL-MAN-001": "stringline.yaml cannot be read or parsed",
    "SL-MAN-002": "the stringline pin is missing, malformed or another release",
    "SL-MAN-003": "org is not a GitHub organization handle",
    "SL-MAN-004": "verbs is not a list of snake_case past-tense verbs",
    "SL-MAN-005": "external is not empty",
    "SL-MAN-006": "estate is not a repository pinned at a full commit SHA",
    "SL-MAN-007": "stringline.yaml sets both org and estate",
    "SL-MAN-008": "component is not a component ID",
    "SL-MAN-009": "a uses entry is not a distinct event major or dataset",
    "SL-MAN-010": "property_names is not snake or any",
    "SL-MAN-011": "serving is not a ceiling and a list of BigQuery datasets",
    "SL-READ-001": "a file is not valid YAML",
    "SL-READ-002": "a file is not valid JSON",
    "SL-READ-003": "a required key is missing",
    "SL-READ-004": "a file cannot be read",
    "SL-READ-005": "a file has an unexpected structure",
    "SL-READ-006": "a document is empty or not a mapping",
    "SL-REF-001": "a derived ID is invalid",
    "SL-REF-002": "a reference is not a typed ID",
    "SL-REF-003": "a reference names the wrong kind",
    "SL-REF-004": "a reference names nothing the estate defines",
    "SL-REF-005": "an ID is defined twice",
    "SL-OWN-001": "a CODEOWNERS pattern is not supported",
    "SL-OWN-002": "CODEOWNERS differs from the catalog owners",
    "SL-OWN-003": "a group or user is outside the default namespace",
    "SL-OWN-004": "a declaration or control file has no code owner",
    "SL-OWN-005": "a declared owner is not among the code owners",
    "SL-CAT-001": "a service directory does not match its namespace and name",
    "SL-CAT-002": "an entity kind is in the wrong catalog file",
    "SL-CAT-003": "an OpenAPI API does not point to ./openapi.yaml",
    "SL-CAT-004": "a substitution is not a relative path inside the estate",
    "SL-CAT-005": "a substitution names a missing file",
    "SL-CTX-001": "a context file lacks OKF frontmatter",
    "SL-CTX-002": "OKF frontmatter type is missing or is not a non-blank string",
    "SL-CTX-003": "a context page changed, and other files link to its concept",
    "SL-CTX-004": "a context page has neither a body nor a non-blank description",
    "SL-CTX-005": "a relative link in a context page has a missing or inaccessible target",
    "SL-CON-001": "an ODCS domain, name or id does not match the path",
    "SL-CON-002": "an ODCS contract does not have one schema object",
    "SL-CON-003": "two datasets declare the same address",
    "SL-CON-004": "two columns of a dataset share a match name",
    "SL-CON-005": "a column's personalData is not none, indirect or direct, or is given twice",
    "SL-CON-006": "a contract does not match the packaged ODCS schema",
    "SL-CON-007": "a contract's BigQuery or partition custom property is invalid",
    "SL-SRV-001": ("with serving set, a contract does not say where its table lives, or a reader loads a file "
                   "Stringline does not check"),
    "SL-SRV-002": "a served column has no personalData label or one above the serving ceiling",
    "SL-ONT-001": "an ontology name does not match its file or its file is not named after a namespace",
    "SL-ONT-002": "an ontology lacks its default owner",
    "SL-ONT-003": "a concept name has no reversible snake_case ID within the name limit",
    "SL-ONT-004": "a context page has no local ontology concept or its owner differs",
    "SL-ONT-005": "a stub names another concept or one in its own namespace, or disagrees with its target's type, supertypes or identifier",
    "SL-ONT-006": "a mapping has the wrong namespace, name or references, lacks a sibling, or supplies object mappings for a derived concept",
    "SL-ONT-007": "an event concept from an ontology is not an EntityType",
    "SL-SEM-001": "an Ossie model name does not match its file, or the file is not named after a namespace",
    "SL-SEM-002": "an Ossie model does not match the packaged schema",
    "SL-SEM-003": "a metric's source_tables, executable or date_field does not resolve against the contracts",
    "SL-SEM-004": ("an executable metric uses disallowed SQL, divides by literal zero or reads a column its contract "
                   "does not declare, label or type to fit"),
    "SL-SEM-005": "a dimension cannot filter or split the executable metrics of its table",
    "SL-SEM-006": "a metric extension key looks like a misspelt reader key",
    "SL-SEM-007": "an executable metric lacks a non-blank description",
    "SL-POL-001": "a Cedar policy lacks @id",
    "SL-POL-002": "a Cedar file cannot be split into policies",
    "SL-EVT-001": "an event file name does not follow <entity>.<action>.v<major>.schema.yaml",
    "SL-EVT-002": "a schema is invalid",
    "SL-EVT-003": "an event title does not match the path",
    "SL-EVT-004": "an event name is too long or its namespace is invalid",
    "SL-EVT-005": "an event uses the reserved namespace otel",
    "SL-EVT-006": "an event action is not a known past-tense verb",
    "SL-EVT-007": "a property name is not a string, or not snake_case where property_names is snake",
    "SL-EVT-008": "a CloudEvents fixture differs from its event",
    "SL-EVT-009": "a fixture does not validate against its schema",
    "SL-EVT-010": "a fixture is in no event major's folder",
    "SL-EVT-011": "a $ref cannot be resolved",
    "SL-EVT-012": "a schema uses a reference form or keyword outside Stringline's JSON Schema subset",
    "SL-EVT-013": "x-event.status is not draft, active or retired",
    "SL-EVT-014": "a CloudEvents fixture breaks the CloudEvents schema",
    "SL-EVT-015": "an x-personal-data label is not none, indirect or direct",
    "SL-EVT-016": "an event's x-event block does not match the packaged schema",
    "SL-EVO-001": "an event schema change breaks payloads valid before",
    "SL-EVO-002": "an event schema change needs the schema-change-reviewed label",
    "SL-EVO-003": "an event major was removed",
    "SL-EVO-004": "a fixture from the merge base was removed",
    "SL-EVO-005": "a fixture from the merge base fails the current schema",
    "SL-EVO-006": "an event major that was active or retired at the merge base became draft",
    "SL-EVO-007": "a sink payload schema changed, was replaced or was removed",
    "SL-EVO-008": "a sink that was off at the merge base is turned on",
    "SL-EVO-009": "the fields a sink mapping lists changed",
    "SL-EVO-010": "a column's personalData label was lowered",
    "SL-EVO-011": "a column's personalData label was removed",
    "SL-EVO-012": "a dataset contract has a breaking change",
    "SL-EVO-013": "a dataset contract was removed",
    "SL-EVO-014": "a dataset stopped being served or the serving ceiling was raised",
    "SL-SNK-001": "a sink profile does not match its file name",
    "SL-SNK-002": "a sink mapping lacks its event major",
    "SL-SNK-003": "a sink mapping names an event major no file declares",
    "SL-SNK-004": "a sink maps an event major twice",
    "SL-SNK-005": "a sink mapping lacks a fixture pair",
    "SL-SNK-006": "a sink fixture does not validate against its schema",
    "SL-SNK-007": "expected.json differs from input.json under the declared transform",
    "SL-SNK-008": "sink fixture pairs are schema-checked only, beside the fields a mapping lists as copies",
    "SL-SNK-009": "an explicit sink needs a name for an event",
    "SL-SNK-010": "a mapped name exceeds max_name",
    "SL-SNK-011": "two events map to one name in a sink",
    "SL-SNK-012": "a sink maps one dataset to one name twice",
    "SL-SNK-013": "a sink mapping has both or neither of event and dataset",
    "SL-SNK-014": "a sink mapping reads a column its dataset does not declare",
    "SL-SNK-015": "a sink mapping copies a property its event major does not declare",
    "SL-SNK-016": "a sink mapping copies two properties to one key",
    "SL-SNK-017": "expected.json does not hold the value of a field the mapping copies",
    "SL-SNK-018": "a sink mapping copies a property to a key that is no column of the dataset it lands in",
    "SL-SNK-019": "a personal event property lands in a column labelled lower or not labelled",
    "SL-SNK-020": "no fixture pair exercises a field a sink mapping copies",
    "SL-SNK-021": "a file or folder under sinks/ is a symbolic link",
    "SL-SNK-022": "a sink profile does not match the packaged schema",
    "SL-SNK-023": "a copied dataset column needs an authored payload schema",
    "SL-GIT-001": "there is no Git history, so breaking-change checks are skipped",
    "SL-GIT-002": "the base has no stringline.yaml, so breaking-change checks may compare nothing",
    "SL-GIT-003": "Git history cannot be read",
    "SL-GIT-004": "the base is HEAD and the estate is clean",
    "SL-EXP-001": "a schema or contract file differs from what export writes for the working estate",
    "SL-LINK-001": "a linked repository lists nothing under uses, or the command does not apply there",
    "SL-LINK-002": "component, a used ID or a used event major is not defined by the estate at the pinned commit",
    "SL-LINK-003": "a linked manifest pins its own repository",
    "SL-LOCK-001": "stringline.lock.json is missing, unreadable or not in the shape sync writes",
    "SL-LOCK-002": "stringline.lock.json has a format this release does not read",
    "SL-LOCK-003": "stringline.lock.json repeats a key",
    "SL-LOCK-004": "stringline.lock.json does not hold the estate stringline.yaml pins",
    "SL-LOCK-005": "stringline.lock.json holds other IDs or event majors than stringline.yaml names",
    "SL-LOCK-006": "a schema or contract file is missing, not in the lock or differs from its sha256",
    "SL-LOCK-007": "a link, a special file, or a directory that cannot be listed or written stands at the lock, at "
                   "stringline/ or below stringline/events/ or stringline/contracts/",
    "SL-LOCK-008": "a name at the lock, at stringline/ or below stringline/events/ or stringline/contracts/ differs only in case from one sync "
                   "writes",
    "SL-SYNC-001": "the pinned commit cannot be fetched or read",
    "SL-SYNC-002": "the pinned estate has a symlink, a submodule or a path outside the estate",
    "SL-SYNC-003": "the estate at the pinned commit does not check clean, so it has no export",
    "SL-SYNC-004": "stringline.lock.json or a schema or contract file differs from what sync writes for the pinned commit",
    "SL-SYNC-005": "a used event schema has no JSON form or is not JSON Schema 2020-12",
    "SL-USE-001": "a used dataset lacks a listed column",
    "SL-USE-002": "a used dataset or event major is retired",
    "SL-USE-003": "a used dataset is deprecated",
    "SL-USE-004": "a used event major is a draft",
}


@dataclass(frozen=True)
class Diagnostic:
    """One finding. file is estate-relative; path is a field path, a JSON path ($…) into a payload or an RFC 6901
    pointer (/…) into a schema."""
    code: str
    message: str
    file: str | None = None
    path: str | None = None
    severity: str = "error"
    # How the human line names the location when file and path cannot, e.g. several files.
    where: str | None = None

    def __post_init__(self):
        if self.code not in CODES or self.severity not in {"error", "warning", "note"}:
            raise ValueError(f"unknown diagnostic {self.code} {self.severity}")

    def location(self):
        if self.where is not None or not self.file:
            return self.where
        if not self.path:
            return self.file
        if self.path.startswith(("$", "/")):
            return f"{self.file}: {self.path}"
        return f"{self.file}:{self.path}"

    def __str__(self):
        location = self.location()
        text = f"{location}: {self.message}" if location else self.message
        return f"{self.code} {text}" if self.severity == "error" else f"{self.severity}: {self.code} {text}"

    def json(self):
        return {"file": self.file, "path": self.path, "code": self.code, "severity": self.severity, "message": self.message}


class InputError(ValueError):
    """An expected input error reported by the CLI."""


class Invalid(Exception):
    """A file that cannot be checked further; file names it when it is not the file being checked, path the place."""

    def __init__(self, message, file=None, code="SL-READ-006", path=None):
        super().__init__(message)
        self.file = file
        self.code = code
        self.path = path


# Why Git failed, in words of our own: Git repeats configured URLs, tokens and all, so Stringline prints nothing Git
# wrote. The first row that matches wins.
GIT_FAILURES = (
    (("not our ref", "couldn't find remote ref", "no such remote ref"), "unknown commit"),
    (("Authentication failed", "Permission denied", "could not read Username", "error: 401", "error: 403"),
     "access denied"),
    (("does not appear to be a git repository", "Repository not found", "error: 404"), "no repository there, or no access"),
    (("Could not resolve host", "Failed to connect", "Connection refused", "timed out"), "cannot reach the host"),
    (("not allowed",), "Git may fetch over https, ssh or file only"),
    (("config",), "invalid Git configuration"),
    (("not a git repository",), "Git cannot open the repository"),
    (("unknown revision", "bad revision", "Not a valid object name", "ambiguous argument", "invalid object name"),
     "unknown revision"),
)


def git_failure(error):
    """A short fixed reason for a failed Git command, whatever its stderr holds."""
    text = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr or ""
    return next((reason for needles, reason in GIT_FAILURES if any(needle in text for needle in needles)), "Git failed")


def as_mapping(value, what, *, path=None):
    """Return value if it is a mapping; otherwise say what it should have been."""
    if not isinstance(value, dict):
        raise Invalid(f"{what} is empty" if value is None else f"{what} must be a mapping", path=path)
    return value


def reason(error):
    """Why a file could not be read or written, without the path or bytes the error repeats: the system's reason for an
    OSError, and for a UnicodeError that the text is not UTF-8."""
    if isinstance(error, UnicodeError):
        return "not UTF-8 text"
    return error.strerror or type(error).__name__


class Unreadable(yaml.constructor.ConstructorError):
    """A YAML error from a Stringline loader; its message quotes none of the text."""


class SafeLoader(yaml.SafeLoader):
    """PyYAML's safe loader, except that its own constructors' crashes are YAML errors at the value."""

    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep)
        # PyYAML's own constructors fail this way on values such as !!int "", !!bool maybe, !!int x or 2026-02-31.
        except (IndexError, KeyError, AttributeError, ValueError) as error:
            # Only tags with a constructor get here, so the tag is one of YAML's own.
            tag = node.tag.replace("tag:yaml.org,2002:", "!!")
            raise Unreadable(None, None, f"cannot read the value as {tag}", node.start_mark) from error


class EstateLoader(SafeLoader):
    """The safe loader, except that plain dates stay strings, as datacontract-cli reads them and as JSON has them."""
    yaml_implicit_resolvers = {first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
                               for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


class DuplicateKey(Unreadable):
    """Two explicit keys in a declaration mapping would overwrite each other."""


class SchemaLoader(EstateLoader):
    """Read schema-gated declarations with YAML 1.2 core scalar types."""

    core_bool = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
    core_int = re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$")
    core_float = re.compile(r"^(?:[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|"
                            r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$")

    yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in resolvers
                if tag.rsplit(":", 1)[1] not in {"bool", "int", "float", "value"}]
        for first, resolvers in EstateLoader.yaml_implicit_resolvers.items()
    }

    def __init__(self, stream):
        super().__init__(stream)
        self.checked_keys = set()

    def flatten_mapping(self, node):
        if node in self.checked_keys:
            return super().flatten_mapping(node)
        self.checked_keys.add(node)
        seen = set()
        for key_node, _ in node.value:
            # A local key can override a key inherited through a YAML merge.
            key = (key_node.tag, key_node.value) if key_node.tag.endswith(":merge") else self.construct_object(key_node)
            try:
                if key in seen:
                    raise DuplicateKey(None, None, "duplicate mapping key", key_node.start_mark)
                seen.add(key)
            except TypeError:
                # The underlying constructor reports an unhashable key with its location.
                pass
        return super().flatten_mapping(node)

    def core_scalar(self, node, pattern):
        value = self.construct_scalar(node)
        if not pattern.fullmatch(value):
            raise ValueError("invalid YAML 1.2 core scalar")
        return value

    def construct_core_bool(self, node):
        return self.core_scalar(node, self.core_bool).lower() == "true"

    def construct_core_int(self, node):
        value = self.core_scalar(node, self.core_int)
        if value.startswith(("0o", "0x")):
            return int(value, 0)
        return int(value, 10)

    def construct_core_float(self, node):
        self.core_scalar(node, self.core_float)
        return self.construct_yaml_float(node)


SchemaLoader.add_implicit_resolver("tag:yaml.org,2002:bool", SchemaLoader.core_bool, "tTfF")
SchemaLoader.add_implicit_resolver("tag:yaml.org,2002:int", SchemaLoader.core_int, "-+0123456789")
SchemaLoader.add_implicit_resolver("tag:yaml.org,2002:float", SchemaLoader.core_float, "-+0123456789.")
SchemaLoader.add_constructor("tag:yaml.org,2002:bool", SchemaLoader.construct_core_bool)
SchemaLoader.add_constructor("tag:yaml.org,2002:int", SchemaLoader.construct_core_int)
SchemaLoader.add_constructor("tag:yaml.org,2002:float", SchemaLoader.construct_core_float)


def place(error):
    """Where PyYAML marks a YAML error, as " at line L, column C" counted from 1; "" if it marks no place."""
    mark = getattr(error, "problem_mark", None) or getattr(error, "context_mark", None)
    return f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""


def yaml_problem(error):
    """One line for a YAML error."""
    if isinstance(error, ReaderError):
        return f"invalid YAML at position {error.position}: unacceptable character #x{error.character:04x}: {error.reason}"
    problem = getattr(error, "problem", None) or getattr(error, "context", None) or str(error)
    return f"invalid YAML{place(error)}: {problem}"
