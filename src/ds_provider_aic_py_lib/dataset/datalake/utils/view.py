"""
**File:** ``view.py``
**Region:** ``ds_provider_aic_py_lib/dataset/datalake/utils/view``

Build one fetch statement from a platinum view and the caller's SELECT.

This module does not parse SQL. Fetch parses every statement itself, with
DuckDB's own parser, and decides what is allowed: one SELECT, listed
functions only, no table functions, and grants per caller. Parsing again
here would only drift from that.

Each declared source becomes a CTE named by its alias, so the view uses the
alias as an ordinary table name::

    WITH platinum AS (
    WITH "employees" AS (SELECT * FROM gold."<dataset id>")
    SELECT * FROM (
    <view>
    ) AS v
    )
    <read>

The aliases are quoted, so a keyword such as ``order`` works as an alias, and
fetch matches them without case. They are visible only inside ``platinum``. A
read that names one fails in fetch as an unknown dataset. Which datasets a
statement reads is checked from fetch's own answer
(``POST /query/validate/``) with :func:`undeclared_datasets`. Fetch lists
every declared source for any statement built this way, because it walks the
alias CTEs too, so that answer says "nothing outside the declared sources",
not "the view uses this source".
"""

import re
from collections.abc import Iterable, Sequence

from ds_resource_plugin_py_lib.common.resource.dataset.errors import ReadError

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_RESERVED = frozenset({"platinum", "gold", "silver", "bronze"})


def compile_platinum_query(view_sql: str, read_sql: str, sources: Sequence[tuple[str, str]]) -> str:
    """Bind the declared sources as CTEs and place ``read_sql`` on top of the view.

    Args:
        view_sql: SELECT that defines the platinum relation. It names sources by alias.
        read_sql: SELECT that names ``platinum``.
        sources: ``(alias, gold dataset id)`` pairs the view may read.

    Returns:
        One ``WITH platinum AS ( ... ) SELECT ...`` statement.

    Raises:
        ReadError: The view or the read is empty, or a source alias or id is not usable.
    """
    view = view_sql.strip().rstrip(";").strip()
    read = read_sql.strip().rstrip(";").strip()
    if not view:
        raise ReadError(message="The view SQL is required.")
    if not read:
        raise ReadError(message="SQL is required.")

    bound = ", ".join(f'"{alias}" AS (SELECT * FROM gold."{dataset_id}")' for alias, dataset_id in _validated(sources))
    return f"WITH platinum AS (\nWITH {bound}\nSELECT * FROM (\n{view}\n) AS v\n)\n{read}"


def declared_datasets(sources: Sequence[tuple[str, str]]) -> set[str]:
    """Names fetch reports for the declared sources, such as ``gold.<dataset id>``.

    Fetch lower-cases the names it reports, so these are lower case too.
    """
    return {f"gold.{dataset_id}".lower() for _alias, dataset_id in _validated(sources)}


def undeclared_datasets(reported: Iterable[str], allowed: Iterable[str]) -> list[str]:
    """Names in ``reported`` that are not in ``allowed``, compared without case, sorted."""
    permitted = {name.lower() for name in allowed}
    return sorted({name.lower() for name in reported} - permitted)


def _validated(sources: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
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
