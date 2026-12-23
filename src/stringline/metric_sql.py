"""The SQL an executable metric may use. docs/reference.md defines it and conformance/metric-sql.json holds its cases,
which an agent reader tests its own parser against."""
from datetime import date
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


AGGREGATES = (exp.Sum, exp.Count, exp.CountIf, exp.Min, exp.Max, exp.Avg)
LOGIC = (exp.And, exp.Or, exp.Not, exp.Paren)
CONDITIONS = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.In, exp.Between, exp.Is, exp.And, exp.Or, exp.Not)
ONE, TWO = {"this"}, {"this", "expression"}
# Every node an expression may hold and the arguments it may set, so IGNORE NULLS, ORDER BY, OVER or a table name
# fails. Exact types only: a subclass is another construct.
ALLOWED = {
    exp.Sum: ONE, exp.Count: {"this", "big_int"}, exp.CountIf: ONE, exp.Min: ONE, exp.Max: ONE, exp.Avg: ONE,
    exp.Distinct: {"expressions"}, exp.Star: set(),
    exp.SafeDivide: TWO, exp.Nullif: TWO, exp.Coalesce: {"this", "expressions"}, exp.Round: {"this", "decimals"},
    exp.Abs: ONE, exp.Add: TWO, exp.Sub: TWO, exp.Mul: TWO, exp.Div: TWO, exp.Neg: ONE, exp.Paren: ONE,
    exp.Cast: {"this", "to"}, exp.DataType: ONE,
    exp.If: {"this", "true", "false"}, exp.Case: {"this", "ifs", "default"},
    exp.In: {"this", "expressions"}, exp.Between: {"this", "low", "high"}, exp.Is: TWO, exp.Not: ONE,
    **dict.fromkeys((exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.And, exp.Or), TWO),
    exp.Column: ONE, exp.Identifier: {"this", "quoted"}, exp.Literal: {"this", "is_string"}, exp.Boolean: ONE,
    exp.Null: set(),
}
NUMBERS = {exp.DataType.Type.DOUBLE, exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGINT}
COLUMN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,299}")
# Tested on the text as written, so a string literal cannot hold them either.
FORBIDDEN = ("--", "/*", "*/", "#", ";")


def is_date(node):
    """Whether node is DATE '2026-12-31', which parses as a cast of the string."""
    return type(node) is exp.Cast and node.to.this is exp.DataType.Type.DATE and type(node.this) is exp.Literal and \
        node.this.is_string


def is_literal(node):
    """A string, number, DATE, TRUE or FALSE. NULL is none: a comparison with it is never true."""
    if type(node) is exp.Neg:
        return type(node.this) is exp.Literal and not node.this.is_string
    return type(node) in (exp.Literal, exp.Boolean) or is_date(node)


def spelled(node):
    """The part of an expression to name in a refusal, as BigQuery spells it."""
    if isinstance(node, (exp.Window, exp.Filter, exp.RawString)):
        return {exp.Window: "OVER", exp.Filter: "FILTER", exp.RawString: "a raw string"}[type(node)]
    text = node.sql(dialect="bigquery")
    call = re.match(r"[A-Za-z_][\w.]*\(", text)
    return f"{call[0]})" if call and isinstance(node, (exp.Func, exp.Dot)) else text[:80]


def misplaced(node, inside):
    """Why an allowed node may not stand where it does, or None. inside is whether it is in an aggregate."""
    kind, parent, key = type(node), node.parent, node.arg_key
    if kind in AGGREGATES:
        return "an aggregate inside an aggregate" if inside else None
    if kind is exp.Distinct:
        return None if type(parent) is exp.Count and len(node.expressions) == 1 else "DISTINCT outside COUNT(DISTINCT x)"
    if kind is exp.Star:
        return None if type(parent) is exp.Count else "* outside COUNT(*)"
    if kind is exp.Identifier:
        return None if type(parent) is exp.Column else f"the name {node.name}"
    if kind is exp.Column:
        if not COLUMN.fullmatch(node.name):
            return f"the column name {node.name}"
        return None if inside else f"the column {node.name} outside an aggregate"
    if kind is exp.Cast and node.to.this not in NUMBERS:
        if not is_date(node):
            return f"CAST to {node.to.sql(dialect='bigquery')}; only FLOAT64, NUMERIC and INT64 are"
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", node.this.name):
                raise ValueError
            date.fromisoformat(node.this.name)
        except ValueError:
            return f"the date '{node.this.name}'"
    if kind is exp.Round and node.args.get("decimals") is not None:
        places = node.args["decimals"]
        places = places.this if type(places) is exp.Neg else places
        if not (type(places) is exp.Literal and places.is_int):
            return "ROUND() to anything but a whole number of decimals"
    if not inside and (kind in (exp.If, exp.Case, exp.Boolean, exp.Null, *CONDITIONS) or
                       kind is exp.Literal and node.is_string):
        return f"{spelled(node)} outside an aggregate"
    if kind is exp.If and not (type(parent) is exp.Case and key == "ifs") and node.args.get("false") is None:
        return "IF() without a third argument"
    if kind is exp.Case and node.this and not all(is_literal(branch.this) for branch in node.args["ifs"]):
        return "CASE x WHEN with anything but a literal"
    if kind is exp.In and not (node.expressions and all(map(is_literal, node.expressions))):
        return "IN with anything but a list of literals"
    if kind is exp.Is and type(node.expression) is not exp.Null:
        return "IS with anything but NULL"
    if kind in CONDITIONS:
        # A condition stands in IF, CASE WHEN or COUNTIF, there possibly under AND, OR, NOT and parentheses.
        while type(parent) in LOGIC:
            key, parent = parent.arg_key, parent.parent
        if not (type(parent) is exp.CountIf or type(parent) is exp.If and key == "this" and
                not (type(parent.parent) is exp.Case and parent.arg_key == "ifs" and parent.parent.this)):
            return f"the condition {spelled(node)} outside IF, CASE WHEN and COUNTIF"
    return None


def metric_columns(sql):
    """The lowercased columns an executable metric's SQL reads, sorted; ValueError naming what is not allowed."""
    if not (isinstance(sql, str) and sql.strip()):
        raise ValueError("it has no expression.sql")
    if not re.fullmatch(r"[\x20-\x7e\t\r\n]*", sql):
        raise ValueError("it holds a character that is not printable ASCII")
    for text in FORBIDDEN:
        if text in sql:
            raise ValueError(f"{text} is not allowed, not even in a string")
    try:
        statements = sqlglot.parse(sql, read="bigquery")
    except (SqlglotError, RecursionError):
        raise ValueError("it does not parse as one BigQuery expression") from None
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("it does not parse as one BigQuery expression")
    aggregates, columns = 0, set()
    # Depth first, so a refusal names the first part a person reads.
    for node in statements[0].walk(bfs=False):
        allowed = ALLOWED.get(type(node))
        if allowed is None:
            raise ValueError(f"{spelled(node)} is not allowed")
        extra = [key for key, value in node.args.items() if key not in allowed and value not in (None, False, [])]
        if extra:
            if type(node) is exp.Column:
                raise ValueError(f"the qualified column {spelled(node)} is not allowed; write the bare column name")
            raise ValueError(f"{node.sql(dialect='bigquery')[:80]} is not allowed; its {extra[0]} is outside the allowed SQL")
        ancestor, inside = node.parent, False
        while ancestor is not None and not inside:
            ancestor, inside = ancestor.parent, isinstance(ancestor, AGGREGATES)
        why = misplaced(node, inside)
        if why:
            raise ValueError(f"{why} is not allowed" if not why.endswith(" are") else f"{why} allowed")
        aggregates += type(node) in AGGREGATES
        if type(node) is exp.Column:
            columns.add(node.name.lower())
    if not aggregates:
        raise ValueError("it has no aggregate (SUM, COUNT, COUNTIF, MIN, MAX or AVG)")
    return sorted(columns)
