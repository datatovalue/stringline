"""Check Cedar policies."""
import re

from .checker import CheckContext, Reporter, visible
from .diagnostics import Invalid


# Cedar tokens: whitespace and // comments (unnamed, skipped), strings with escapes, identifiers, then :: or any character.
CEDAR_TOKEN = re.compile(r'\s+|//[^\n]*|(?P<string>"(?:[^"\\]|\\.)*")|(?P<word>[_a-zA-Z][_a-zA-Z0-9]*)|(?P<op>::|.)', re.S)


# Cedar's string escapes: one character, \x and two hex digits up to 7f, or \u{} and one to six hex digits.
# As in Rust, \u{...} may separate its hex digits with underscores after the first: \u{6_f} is o; up to 6 digits count.
CEDAR_ESCAPE = re.compile(r"\\(?:x([0-7][0-9a-fA-F])|u\{([0-9a-fA-F][0-9a-fA-F_]*)\}|(.))", re.S)
CEDAR_CHARACTERS = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def cedar_string(literal):
    """The value of a Cedar string literal, quotes included, with its escapes decoded as Cedar does."""
    def decode(match):
        digits = match[1] or (match[2] or "").replace("_", "")
        code = None if match[3] or len(digits) > 6 else int(digits, 16)
        if match[3] in CEDAR_CHARACTERS:
            return CEDAR_CHARACTERS[match[3]]
        if code is None or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            raise Invalid(f"invalid escape {match[0]} in {literal}", code="SL-POL-002")
        return chr(code)

    return CEDAR_ESCAPE.sub(decode, literal[1:-1])


def cedar_policies(text):
    """Split Cedar policy text into (annotations, entity literals as (type, id)) per policy.

    Tokens keep a ; or a literal in a comment or a string from ending a policy or counting as a reference.
    """
    policies, tokens = [], []
    for match in CEDAR_TOKEN.finditer(text):
        kind, value = match.lastgroup, match[0]
        if kind is None:
            continue
        if value == '"':
            raise Invalid(f"unterminated string at line {text.count(chr(10), 0, match.start()) + 1}", code="SL-POL-002")
        if (kind, value) == ("op", ";"):
            policies.append(tokens)
            tokens = []
        else:
            tokens.append((kind, value))
    if tokens:
        raise Invalid("text after the last policy; end each policy with ;", code="SL-POL-002")
    return [cedar_policy(tokens) for tokens in policies]


def cedar_policy(tokens):
    annotations, i = {}, 0
    while tokens[i:i + 1] == [("op", "@")] and tokens[i + 1:i + 2] and tokens[i + 1][0] == "word":
        key, i = tokens[i + 1][1], i + 2
        if tokens[i:i + 1] == [("op", "(")] and tokens[i + 1:i + 2] and tokens[i + 1][0] == "string" \
                and tokens[i + 2:i + 3] == [("op", ")")]:
            annotations[key], i = cedar_string(tokens[i + 1][1]), i + 3
        else:
            annotations[key] = None
    literals = []
    for j in range(i + 2, len(tokens)):
        # An entity literal is a type path, Name(::Name)*, then :: and a string.
        if tokens[j][0] == "string" and tokens[j - 1] == ("op", "::") and tokens[j - 2][0] == "word":
            start = j - 2
            while start >= 2 and tokens[start - 1] == ("op", "::") and tokens[start - 2][0] == "word":
                start -= 2
            literals.append(("::".join(value for _, value in tokens[start:j - 1:2]), cedar_string(tokens[j][1])))
    return annotations, literals


def check_policies(ctx: CheckContext, cedar: str) -> None:
    reporter = Reporter(ctx)
    root, read = ctx.root, ctx.read
    columns = {f"{id_}.{name}" for id_, names in ctx.contract_rows for name, _ in names}
    for path in visible(root, "policies/*.cedar"):
        with reporter.reading(path):
            for i, (annotations, literals) in enumerate(cedar_policies(read(path))):
                ns, dot, name = (annotations.get("id") or "").partition(".")
                if dot:
                    reporter.define(path, f"policy:{ns}/{name}")
                else:
                    reporter.report("SL-POL-001", path, f'policy[{i}] needs @id("<namespace>.<name>")')
                for type_, target in literals:
                    at = f"policy[{i}].{type_.rsplit('::', 1)[-1]}"
                    kind = {f"{cedar}::Group": "group", f"{cedar}::User": "user", f"{cedar}::Dataset": "dataset"}.get(type_)
                    if kind:
                        reporter.link(path, at, target, kind)
                    # A column is no definition; one of a contract whose columns cannot all be read is not reported again.
                    elif type_ == f"{cedar}::Column" and target not in columns and not any(
                            target.startswith(f"{id_}.") for id_ in ctx.definitions
                            if id_.startswith("dataset:") and ctx.facts.get(id_, {}).get("columns") is None):
                        reporter.report("SL-REF-004", path, f"dangling reference {target}", at)
