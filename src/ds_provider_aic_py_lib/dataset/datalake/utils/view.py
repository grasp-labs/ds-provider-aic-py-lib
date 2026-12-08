"""
**File:** ``view.py``
**Region:** ``ds_provider_aic_py_lib/dataset/datalake/utils/view``

Compile a platinum view and the caller's SELECT into one fetch statement.
"""

import re
from collections.abc import Sequence

from ds_resource_plugin_py_lib.common.resource.dataset.errors import ReadError

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED = frozenset({"platinum", "gold", "silver", "bronze"})
_WITH = re.compile(r"(?is)\s*with\b")
_QUOTED = re.compile(
    r"""(?P<literal>'(?:''|[^'])*')|(?P<schema>gold|silver|bronze)\s*\.\s*"(?P<name>(?:[^"]|"")*)\"""",
    re.IGNORECASE,
)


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
    view = view_sql.strip().rstrip(";")
    read = read_sql.strip().rstrip(";")
    if not view:
        raise ReadError(message="The view SQL is required.")
    if not read:
        raise ReadError(message="SQL is required.")

    validated = _validated_sources(sources)
    bound = _bind_sources(view, validated)
    _guard_read(read, [alias for alias, _dataset_id in validated])
    return f"WITH platinum AS (\n{bound}\n)\n{read}"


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
        seen.add(key)
        validated.append((name, str(dataset_id)))
    validated.sort(key=lambda item: len(item[0]), reverse=True)
    return validated


def _bind_sources(sql: str, sources: Sequence[tuple[str, str]]) -> str:
    bound = sql
    allowed = {dataset_id.lower() for _alias, dataset_id in sources}
    for alias, dataset_id in sources:
        bound = _rewrite_alias(bound, alias, f'gold."{dataset_id}"')
    if _mentions_bare_gold(bound):
        raise ReadError(message="Name each gold dataset by its source alias.")
    _reject_undeclared(bound, allowed, "This view cannot read a dataset that is not one of its sources.")
    return bound


def _guard_read(sql: str, aliases: Sequence[str]) -> None:
    if _WITH.match(sql):
        raise ReadError(message="A platinum read is one SELECT from platinum.")
    if not _references_name(sql, "platinum"):
        raise ReadError(message="A platinum read must select from platinum.")
    if _mentions_bare_gold(sql):
        raise ReadError(message="Name gold datasets in the view, not in the read.")
    _reject_undeclared(sql, set(), "Name gold datasets in the view, not in the read.")
    for alias in aliases:
        if _references_name(sql, alias):
            raise ReadError(message="Name gold datasets in the view, not in the read.")


def _rewrite_alias(sql: str, alias: str, table: str) -> str:
    pattern = re.compile(
        rf"""(?P<literal>'(?:''|[^'])*')"""
        rf"""|(?P<keyword>\b(?:FROM|JOIN|,)\s+){re.escape(alias)}\b(?!\s*\.)"""
        rf"""|(?P<qual>\b{re.escape(alias)}\b(?=\s*\.))""",
        re.IGNORECASE,
    )

    def replace(match: re.Match[str]) -> str:
        literal = match.group("literal")
        if literal is not None:
            return literal
        keyword = match.group("keyword")
        if keyword is not None:
            return f"{keyword}{table}"
        return table

    return pattern.sub(replace, sql)


def _references_name(sql: str, name: str) -> bool:
    pattern = re.compile(
        rf"""(?P<literal>'(?:''|[^'])*')"""
        rf"""|(?P<keyword>\b(?:FROM|JOIN|,)\s+){re.escape(name)}\b(?!\s*\.)"""
        rf"""|(?P<qual>\b{re.escape(name)}\b(?=\s*\.))""",
        re.IGNORECASE,
    )
    return any(match.group("literal") is None for match in pattern.finditer(sql))


def _mentions_bare_gold(sql: str) -> bool:
    pattern = re.compile(
        r"""(?P<literal>'(?:''|[^'])*')|(?P<keyword>\b(?:FROM|JOIN|,)\s+)gold\b(?!\s*\.)""",
        re.IGNORECASE,
    )
    return any(match.group("keyword") is not None for match in pattern.finditer(sql))


def _reject_undeclared(sql: str, allowed: set[str], message: str) -> None:
    for match in _QUOTED.finditer(sql):
        if match.group("schema") is None:
            continue
        schema = match.group("schema").lower()
        name = match.group("name").replace('""', '"').lower()
        if schema != "gold" or name not in allowed:
            raise ReadError(message=message)
