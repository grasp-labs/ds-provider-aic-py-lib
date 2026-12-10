"""
**File:** ``view.py``
**Region:** ``ds_provider_aic_py_lib/dataset/datalake/utils/view``

Compile a platinum view and the caller's SELECT into one fetch statement.

The SQL is tokenized, not pattern-matched, so strings, comments and quoted
identifiers are never mistaken for table references. Every table reference
in the view must be a declared source alias, a declared gold dataset, a CTE
the view defines, or a subquery. Every table reference in the read must be
``platinum`` or a subquery. Table functions, ``INTO`` and row-locking
clauses are rejected. Functions are not checked here: fetch parses every
statement itself and allows only listed functions. This is a client-side
contract check on table references. It is not access control: fetch runs
the statement with the caller's own grants.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from ds_resource_plugin_py_lib.common.resource.dataset.errors import ReadError

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED = frozenset({"platinum", "gold", "silver", "bronze"})

_TOKEN = re.compile(
    r"""
    (?P<comment>--[^\n]*|/\*.*?\*/)
    |(?P<str>[eE]'(?:\\.|''|[^'\\])*'|'(?:''|[^'])*')
    |(?P<dollar>\$\$.*?\$\$|\$(?P<dtag>[A-Za-z_][A-Za-z0-9_]*)\$.*?\$(?P=dtag)\$)
    |(?P<qid>"(?:""|[^"])*")
    |(?P<word>[A-Za-z_][A-Za-z0-9_$]*)
    |(?P<ws>\s+)
    |(?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)

_CLAUSE_WORDS = frozenset(
    {
        "select",
        "where",
        "group",
        "having",
        "order",
        "limit",
        "offset",
        "union",
        "intersect",
        "except",
        "window",
        "qualify",
        "returning",
    }
)
_FROM_IN_FUNCTION = frozenset({"extract", "substring", "trim", "overlay", "position"})
_NOT_A_CLAUSE = "distinct"
_KINDS = ("comment", "str", "dollar", "qid", "word", "ws", "other")
_SET_WORDS = frozenset({"union", "intersect", "except", "all", "distinct"})
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass
class _Tok:
    kind: str
    text: str
    start: int
    end: int

    @property
    def name(self) -> str | None:
        """Identifier text for a word or a double-quoted identifier."""
        if self.kind == "word":
            return self.text
        if self.kind == "qid":
            return self.text[1:-1].replace('""', '"')
        return None

    def is_word(self, *values: str) -> bool:
        """Whether this is an unquoted keyword equal to one of ``values``."""
        return self.kind == "word" and self.text.lower() in values

    def is_punct(self, value: str) -> bool:
        """Whether this is the single punctuation character ``value``."""
        return self.kind == "other" and self.text == value


def compile_platinum_query(view_sql: str, read_sql: str, sources: Sequence[tuple[str, str]]) -> str:
    """Bind gold aliases in ``view_sql`` and place ``read_sql`` on top of that view.

    Args:
        view_sql: SELECT that defines the platinum relation.
        read_sql: SELECT that names ``platinum``.
        sources: ``(alias, gold dataset id)`` pairs the view may read.

    Returns:
        One ``WITH platinum AS ( ... ) SELECT ...`` statement.

    Raises:
        ReadError: The view, the read, or a source reference breaks the contract.
    """
    view = view_sql.strip().rstrip(";").strip()
    read = read_sql.strip().rstrip(";").strip()
    if not view:
        raise ReadError(message="The view SQL is required.")
    if not read:
        raise ReadError(message="SQL is required.")

    validated = _validated_sources(sources)
    bound = _bind_view(view, validated)
    checked = _guard_read(read)
    return f"WITH platinum AS (\n{bound}\n)\n{checked}"


def _validated_sources(sources: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    if not sources:
        raise ReadError(message="A platinum view needs at least one gold source.")

    seen: set[str] = set()
    validated: list[tuple[str, str]] = []
    for alias, dataset_id in sources:
        name = alias.strip()
        key = name.lower()
        if not _IDENT.fullmatch(name) or key in _RESERVED:
            raise ReadError(message=f"Source alias '{alias}' cannot be used in the view.")
        if key in seen:
            raise ReadError(message=f"Source alias '{alias}' is declared more than once.")
        if not str(dataset_id).strip():
            raise ReadError(message=f"Source '{alias}' needs a gold dataset id.")
        if not _ID.fullmatch(str(dataset_id)):
            raise ReadError(message=f"Source '{alias}' has a gold dataset id with characters that are not allowed.")
        seen.add(key)
        validated.append((name, str(dataset_id)))
    return validated


def _tokenize(sql: str) -> tuple[str, list[_Tok]]:
    """Split ``sql`` into tokens. Whitespace and comments are dropped.

    One trailing ``;`` is allowed. It is cut from the returned SQL together
    with anything after it, such as a closing comment.
    """
    tokens: list[_Tok] = []
    for match in _TOKEN.finditer(sql):
        kind = next(name for name in _KINDS if match.group(name) is not None)
        text = match.group()
        if kind == "other" and text in {"'", '"'}:
            raise ReadError(message="The SQL has an unterminated quote.")
        if kind == "other" and text == "/" and sql.startswith("/*", match.start()):
            raise ReadError(message="The SQL has an unterminated comment.")
        if kind == "comment" and text.startswith("/*") and "/*" in text[2:]:
            raise ReadError(message="Nested block comments are not supported.")
        if kind in {"ws", "comment"}:
            continue
        tokens.append(_Tok(kind, text, match.start(), match.end()))
    if tokens and tokens[-1].is_punct(";"):
        sql = sql[: tokens[-1].start].rstrip()
        tokens.pop()
    _check_shape(tokens)
    return sql, tokens


_FORBIDDEN = "A platinum statement cannot write or lock rows."
_WRITE_WORDS = ("insert", "update", "delete", "merge", "truncate")


def _writes(tokens: Sequence[_Tok], index: int) -> bool:
    """Whether a write keyword at ``index`` is a statement, not a call such as ``truncate(x, 2)``."""
    if not tokens[index].is_word(*_WRITE_WORDS):
        return False
    return not (index + 1 < len(tokens) and tokens[index + 1].is_punct("("))


def _locks(tokens: Sequence[_Tok], index: int) -> bool:
    """Whether ``FOR UPDATE | NO KEY UPDATE | SHARE | KEY SHARE`` starts at ``index``."""
    if not tokens[index].is_word("for"):
        return False
    rest = [token.text.lower() if token.kind == "word" else "" for token in tokens[index + 1 : index + 4]]
    return rest[:1] in (["update"], ["share"]) or rest[:2] in (["key", "share"],) or rest[:3] == ["no", "key", "update"]


def _check_shape(tokens: Sequence[_Tok]) -> None:
    depth = 0
    for index, token in enumerate(tokens):
        if token.is_punct(";"):
            raise ReadError(message="Only one SQL statement is allowed.")
        if token.is_word("into") or _writes(tokens, index) or _locks(tokens, index):
            raise ReadError(message=_FORBIDDEN)
        if token.is_punct("("):
            depth += 1
        elif token.is_punct(")"):
            depth -= 1
            if depth < 0:
                raise ReadError(message="The SQL has unbalanced parentheses.")
    if depth != 0:
        raise ReadError(message="The SQL has unbalanced parentheses.")


def _is_distinct_from(tokens: Sequence[_Tok], index: int) -> bool:
    """Whether the ``FROM`` at ``index`` ends ``IS [NOT] DISTINCT FROM``."""
    if index == 0 or not tokens[index - 1].is_word(_NOT_A_CLAUSE):
        return False
    before = tokens[index - 2] if index >= 2 else None
    return before is not None and before.is_word("is", "not")


def _table_positions(tokens: Sequence[_Tok]) -> list[int]:
    """Indexes of tokens that sit where a table name is expected.

    That is right after ``FROM`` or ``JOIN``, and after a comma while the
    current clause at the same parenthesis depth is a ``FROM`` list.
    """
    positions: list[int] = []
    in_from: list[bool] = [False]
    in_function: list[bool] = [False]
    for index, token in enumerate(tokens):
        previous = tokens[index - 1] if index else None
        if token.is_punct("("):
            in_from.append(False)
            in_function.append(previous is not None and previous.is_word(*_FROM_IN_FUNCTION))
            continue
        if token.is_punct(")"):
            in_from.pop()
            in_function.pop()
            continue
        if token.kind == "word":
            lowered = token.text.lower()
            if lowered == "join" or (lowered == "from" and not in_function[-1] and not _is_distinct_from(tokens, index)):
                in_from[-1] = True
                if index + 1 < len(tokens):
                    positions.append(index + 1)
            elif lowered == "table" and (previous is None or previous.is_punct("(") or previous.is_word(*_SET_WORDS)):
                if index + 1 < len(tokens):
                    positions.append(index + 1)
            elif lowered in _CLAUSE_WORDS:
                in_from[-1] = False
        elif token.is_punct(",") and in_from[-1] and index + 1 < len(tokens):
            positions.append(index + 1)
    return positions


def _reference(tokens: Sequence[_Tok], index: int) -> tuple[str | None, str | None, int]:
    """Read the table reference at ``index``.

    Returns ``(schema, name, last_index)``. ``schema`` is set for ``a.b``.
    ``name`` is ``None`` for a subquery. It is ``""`` for anything that is
    not a plain name and not a subquery, which callers reject.
    """
    token = tokens[index]
    if token.is_word("lateral") and index + 1 < len(tokens) and tokens[index + 1].is_punct("("):
        index += 1
        token = tokens[index]
    if token.is_punct("("):
        probe = index
        while probe < len(tokens) and tokens[probe].is_punct("("):
            probe += 1
        if probe < len(tokens) and tokens[probe].is_word("select", "with", "values"):
            return None, None, index
        return None, "", index
    first = token.name
    if first is None:
        return None, "", index
    nxt = tokens[index + 1] if index + 1 < len(tokens) else None
    if nxt is not None and nxt.is_punct("("):
        return None, "", index  # table function: not allowed
    if nxt is not None and nxt.is_punct(".") and index + 2 < len(tokens):
        second = tokens[index + 2]
        if second.name is not None:
            schema = first if token.kind == "qid" else first.lower()
            member = second.name if second.kind == "qid" else second.name.lower()
            return schema, member, index + 2
    return None, first, index


def _matching_parens(tokens: Sequence[_Tok]) -> dict[int, int]:
    """Map the index of each ``(`` to the index of its ``)``."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for index, token in enumerate(tokens):
        if token.is_punct("("):
            stack.append(index)
        elif token.is_punct(")") and stack:
            pairs[stack.pop()] = index
    return pairs


def _cte_scopes(tokens: Sequence[_Tok]) -> list[tuple[str, int, int]]:
    """``(name, first index, last index)`` for each CTE a ``WITH`` list defines.

    A CTE is visible inside the parentheses that contain its ``WITH``, or in
    the whole statement when the ``WITH`` is at the top level.
    """
    pairs = _matching_parens(tokens)
    enclosing: dict[int, tuple[int, int]] = {}
    stack: list[int] = []
    for index, token in enumerate(tokens):
        enclosing[index] = (stack[-1], pairs[stack[-1]]) if stack else (0, len(tokens))
        if token.is_punct("("):
            stack.append(index)
        elif token.is_punct(")") and stack:
            stack.pop()

    scopes: list[tuple[str, int, int]] = []
    for start, token in enumerate(tokens):
        if token.is_word("with"):
            first, last = enclosing[start]
            scopes.extend((name, first, last) for name in _with_list(tokens, pairs, start))
    return scopes


def _with_list(tokens: Sequence[_Tok], pairs: dict[int, int], start: int) -> list[str]:
    """CTE names defined by the ``WITH`` at ``start``. Empty when it is not a CTE list."""
    end = len(tokens)
    cursor = start + 1
    if cursor < end and tokens[cursor].is_word("recursive"):
        cursor += 1
    found: list[str] = []
    while cursor < end:
        name = tokens[cursor].name
        cursor += 1
        if name is None:
            break
        if cursor < end and tokens[cursor].is_punct("("):
            cursor = pairs.get(cursor, end) + 1
        if cursor >= end or not tokens[cursor].is_word("as"):
            break
        cursor += 1
        while cursor < end and tokens[cursor].is_word("not", "materialized"):
            cursor += 1
        if cursor >= end or not tokens[cursor].is_punct("("):
            break
        found.append(name.lower())
        cursor = pairs.get(cursor, end) + 1
        if cursor < end and tokens[cursor].is_punct(","):
            cursor += 1
            continue
        break
    return found


_NOT_SOURCE = "This view cannot read a dataset that is not one of its sources."


def _bind_view(sql: str, sources: Sequence[tuple[str, str]]) -> str:
    sql, tokens = _tokenize(sql)
    if not tokens or not (tokens[0].is_word("select", "with", "values") or tokens[0].is_punct("(")):
        raise ReadError(message="The view SQL must be one SELECT.")
    aliases = {alias.lower(): dataset_id for alias, dataset_id in sources}
    allowed_ids = {dataset_id for _alias, dataset_id in sources}
    ctes = _cte_scopes(tokens)

    edits: dict[int, str] = {}
    for index in _table_positions(tokens):
        schema, name, _last = _reference(tokens, index)
        if schema is None and name is None:
            continue  # subquery
        if schema is None:
            key = (name or "").lower()
            if key in aliases:
                edits[index] = _gold(aliases[key])
            elif key == "gold":
                raise ReadError(message="Name each gold dataset by its source alias.")
            elif not any(name == key and first <= index <= last for name, first, last in ctes):
                raise ReadError(message=_NOT_SOURCE)
        elif schema != "gold" or (name or "") not in allowed_ids:
            raise ReadError(message=_NOT_SOURCE)

    # A qualifier such as ``employees.id`` names the source by its alias.
    for index, token in enumerate(tokens[:-1]):
        name = token.name
        if name is None or not tokens[index + 1].is_punct("."):
            continue
        if index and tokens[index - 1].is_punct("."):
            continue
        key = name.lower()
        if key in aliases and index not in edits:
            edits[index] = _gold(aliases[key])

    return _apply(sql, tokens, edits)


def _gold(dataset_id: str) -> str:
    return f'gold."{dataset_id}"'


def _apply(sql: str, tokens: Sequence[_Tok], edits: dict[int, str]) -> str:
    out: list[str] = []
    cursor = 0
    for index in sorted(edits):
        token = tokens[index]
        out.append(sql[cursor : token.start])
        out.append(edits[index])
        cursor = token.end
    out.append(sql[cursor:])
    return "".join(out)


def _guard_read(sql: str) -> str:
    """Check the read and return it without a trailing ``;``."""
    sql, tokens = _tokenize(sql)
    if tokens and tokens[0].is_word("with"):
        raise ReadError(message="A platinum read is one SELECT from platinum.")
    if not tokens or not (tokens[0].is_word("select", "values") or tokens[0].is_punct("(")):
        raise ReadError(message="A platinum read is one SELECT from platinum.")

    reads_platinum = False
    for index in _table_positions(tokens):
        schema, name, _last = _reference(tokens, index)
        if schema is None and name is None:
            continue  # subquery
        if schema is None and (name or "").lower() == "platinum":
            reads_platinum = True
            continue
        raise ReadError(message="Name gold datasets in the view, not in the read.")
    if not reads_platinum:
        raise ReadError(message="A platinum read must select from platinum.")
    return sql
