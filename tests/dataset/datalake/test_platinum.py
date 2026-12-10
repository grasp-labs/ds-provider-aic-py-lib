"""
**File:** ``test_platinum.py``
**Region:** ``tests/dataset/datalake/test_platinum``

Unit tests for the read-only AIC platinum view.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from ds_protocol_http_py_lib.enums import AuthType
from ds_resource_plugin_py_lib.common.resource.dataset.errors import ReadError
from ds_resource_plugin_py_lib.common.resource.errors import NotSupportedError
from ds_resource_plugin_py_lib.common.resource.linked_service.errors import ConnectionError

from ds_provider_aic_py_lib.dataset.datalake import (
    AICPlatinumDataset,
    AICPlatinumDatasetSettings,
    PlatinumGoldSource,
    PlatinumReadSettings,
    PlatinumViewSettings,
)
from ds_provider_aic_py_lib.dataset.datalake.utils.view import compile_platinum_query
from ds_provider_aic_py_lib.enums import ResourceType
from ds_provider_aic_py_lib.linked_service.identity import (
    AICIdentityLinkedService,
    AICIdentityLinkedServiceSettings,
    AICIdentityOAuth2AuthSettings,
)

EMPLOYEES = UUID("11111111-1111-4111-8111-111111111111")
TRANSACTIONS = UUID("22222222-2222-4222-8222-222222222222")
VIEW = """
SELECT e.employee_id, e.name, t.amount
FROM employees e
JOIN transactions t ON t.employee_id = e.employee_id
""".strip()
READ = "SELECT name, amount FROM platinum WHERE amount > 10 ORDER BY employee_id"


def _pair() -> list[tuple[str, str]]:
    return [("employees", str(EMPLOYEES)), ("transactions", str(TRANSACTIONS))]


def _service() -> AICIdentityLinkedService:
    service = AICIdentityLinkedService(
        id=UUID("3c0ff9f2-b261-5cb2-b46c-1e5d9672a754"),
        name="aic-identity",
        version="v1.0.0",
        settings=AICIdentityLinkedServiceSettings(
            auth_type=AuthType.OAUTH2,
            oauth2=AICIdentityOAuth2AuthSettings(client_id="client", client_secret="secret"),
        ),
    )
    service._session = MagicMock()
    return service


def _sources() -> list[PlatinumGoldSource]:
    return [
        PlatinumGoldSource(alias="employees", dataset_id=EMPLOYEES),
        PlatinumGoldSource(alias="transactions", dataset_id=TRANSACTIONS),
    ]


def _response(payload: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.json.return_value = payload
    response.text = json.dumps(payload)
    return response


def _page(rows: list[list[object]], *, truncated: bool) -> dict[str, object]:
    return {
        "columns": [{"name": "n", "type": "BIGINT"}],
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "elapsed_ms": 1,
    }


def _dataset(**overrides: object) -> AICPlatinumDataset:
    read = overrides.pop("read", PlatinumReadSettings(sql=READ))
    view = overrides.pop("view", PlatinumViewSettings(sql=VIEW))
    sources = overrides.pop("sources", _sources())
    settings = AICPlatinumDatasetSettings(
        sources=sources,  # type: ignore[arg-type]
        view=view,  # type: ignore[arg-type]
        primary_key_fields=["employee_id"],
        read=read,  # type: ignore[arg-type]
        validate_view=bool(overrides.pop("validate_view", False)),
    )
    return AICPlatinumDataset(
        id=UUID("33333333-3333-4333-8333-333333333333"),
        name="employee-spend",
        version="v1.0.0",
        linked_service=_service(),
        settings=settings,
    )


def test_read_posts_the_view_under_the_caller_select() -> None:
    """Aliases become gold ids. The caller SELECT stays on platinum."""
    dataset = _dataset()
    dataset.linked_service.connection.post.return_value = _response(_page([[1]], truncated=False))

    dataset.read()

    posted = dataset.linked_service.connection.post.call_args.kwargs["json"]["sql"]
    assert posted == (
        "WITH platinum AS (\n"
        "SELECT e.employee_id, e.name, t.amount\n"
        f'FROM gold."{EMPLOYEES}" e\n'
        f'JOIN gold."{TRANSACTIONS}" t ON t.employee_id = e.employee_id\n'
        ")\n"
        "SELECT name, amount FROM platinum WHERE amount > 10 ORDER BY employee_id"
    )
    assert "pagination" not in dataset.checkpoint
    assert dataset.operation.success is True


def test_compile_rewrites_qualifiers_and_keeps_string_literals() -> None:
    """A qualifier uses the gold id. A quoted id inside a string stays text."""
    other = "99999999-9999-4999-8999-999999999999"
    sql = compile_platinum_query(
        f"SELECT employees.employee_id FROM employees WHERE note = 'gold.\"{other}\"'",
        "SELECT employee_id FROM platinum",
        [("employees", str(EMPLOYEES))],
    )
    assert f'gold."{EMPLOYEES}".employee_id' in sql
    assert f'FROM gold."{EMPLOYEES}"' in sql
    assert f"note = 'gold.\"{other}\"'" in sql


def test_compile_accepts_a_declared_quoted_gold_id() -> None:
    """The view may name a source by its gold id as well as by its alias."""
    sql = compile_platinum_query(
        f'SELECT employee_id FROM gold."{EMPLOYEES}"',
        "SELECT employee_id FROM platinum",
        [("employees", str(EMPLOYEES))],
    )
    assert f'gold."{EMPLOYEES}"' in sql


@pytest.mark.parametrize(
    ("view", "read", "sources", "match"),
    [
        ("", READ, [("employees", str(EMPLOYEES))], "view SQL is required"),
        (VIEW, "  ", [("employees", str(EMPLOYEES))], "SQL is required"),
        (VIEW, READ, [], "at least one gold source"),
        (VIEW, READ, [("gold", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("1bad", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("employees", str(EMPLOYEES)), ("Employees", str(TRANSACTIONS))], "more than once"),
        (VIEW, READ, [("employees", "  ")], "needs a gold dataset id"),
        ("SELECT 1 FROM gold", READ, [("employees", str(EMPLOYEES))], "source alias"),
        (f'SELECT 1 FROM gold."{TRANSACTIONS}"', READ, [("employees", str(EMPLOYEES))], "not one of its sources"),
        ('SELECT 1 FROM silver."abc"', READ, [("employees", str(EMPLOYEES))], "not one of its sources"),
        (VIEW, "WITH recent AS (SELECT 1) SELECT * FROM platinum", _pair(), "one SELECT"),
        (VIEW, "SELECT 1", _pair(), "must select from platinum"),
        (VIEW, "SELECT * FROM platinum JOIN gold g ON true", _pair(), "not in the read"),
        (VIEW, f'SELECT * FROM platinum JOIN gold."{EMPLOYEES}" g ON true', _pair(), "not in the read"),
        (VIEW, "SELECT * FROM platinum JOIN employees e ON true", _pair(), "not in the read"),
    ],
)
def test_compile_rejects_a_broken_contract(view: str, read: str, sources: list[tuple[str, str]], match: str) -> None:
    """The view, its sources, and the read are one contract."""
    with pytest.raises(ReadError, match=match):
        compile_platinum_query(view, read, sources)


def test_read_requires_sql() -> None:
    """read() does not invent a statement."""
    dataset = _dataset(read=None)
    with pytest.raises(ReadError, match="SQL is required"):
        dataset.read()


def test_read_warns_when_later_pages_have_no_order_by(caplog: pytest.LogCaptureFixture) -> None:
    """A multi-page read without ORDER BY warns once and still returns the rows."""
    dataset = _dataset(read=PlatinumReadSettings(sql="SELECT name FROM platinum"))
    dataset.linked_service.connection.post.side_effect = [
        _response(_page([[1]], truncated=True)),
        _response(_page([[2]], truncated=False)),
    ]

    with caplog.at_level(logging.WARNING):
        dataset.read()

    assert dataset.output["n"].tolist() == [1, 2]
    assert caplog.text.count("without ORDER BY") == 1
    assert dataset.checkpoint.get("pagination") is None


def test_read_keeps_partial_output_when_a_later_page_fails() -> None:
    """A failed later page leaves the rows already fetched and the next offset."""
    dataset = _dataset()
    dataset.linked_service.connection.post.side_effect = [
        _response(_page([[3]], truncated=True)),
        ConnectionError(message="fetch down"),
    ]

    with pytest.raises(ReadError, match="fetch down"):
        dataset.read()

    assert dataset.output["n"].tolist() == [3]
    assert dataset.checkpoint["pagination"] == {"offset": 1}
    assert dataset.operation.success is False


def test_read_raises_when_a_truncated_page_has_no_rows() -> None:
    """A truncated page with no continuation fails and keeps the checkpoint."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": 4}}
    dataset.linked_service.connection.post.return_value = _response(_page([], truncated=True))

    with pytest.raises(ReadError, match="no rows to continue"):
        dataset.read()

    assert dataset.checkpoint["pagination"] == {"offset": 4}
    posted = dataset.linked_service.connection.post.call_args.kwargs["json"]["sql"]
    assert "OFFSET 4" in posted


def test_fresh_read_sends_cache_control() -> None:
    """fresh asks fetch to skip its cache."""
    dataset = _dataset(read=PlatinumReadSettings(sql=READ, fresh=True))
    dataset.linked_service.connection.post.return_value = _response(_page([[1]], truncated=False))

    dataset.read()

    headers = dataset.linked_service.connection.post.call_args.kwargs["headers"]
    assert headers["Cache-Control"] == "no-cache"


def test_read_wraps_a_bad_later_page_and_keeps_earlier_rows() -> None:
    """A page that cannot be deserialized is still a ReadError after partial output."""
    dataset = _dataset()
    dataset.linked_service.connection.post.side_effect = [
        _response(_page([[1]], truncated=True)),
        _response({"columns": [{"name": "n", "type": "BIGINT"}], "rows": "nope", "truncated": False, "row_count": 0}),
    ]

    with pytest.raises(ReadError, match="rows"):
        dataset.read()

    assert dataset.output["n"].tolist() == [1]
    assert dataset.checkpoint["pagination"] == {"offset": 1}


def test_read_rejects_a_non_object_body() -> None:
    """Fetch must return a JSON object."""
    dataset = _dataset()
    response = MagicMock()
    response.json.return_value = []
    dataset.linked_service.connection.post.return_value = response

    with pytest.raises(ReadError, match="not an object"):
        dataset.read()


def test_list_and_mutations_are_not_supported() -> None:
    """A platinum dataset is a view. It does not publish rows or list the catalog."""
    dataset = _dataset()
    for method in ("list", "create", "update", "upsert", "delete", "purge", "rename"):
        with pytest.raises(NotSupportedError):
            getattr(dataset, method)()


def test_close_and_type() -> None:
    """The dataset closes the identity session and names its resource type."""
    dataset = _dataset()
    dataset.linked_service._http.close = MagicMock()
    assert dataset.type == ResourceType.DATASET_PLATINUM
    assert dataset.supports_checkpoint is True
    assert dataset.serializer is None
    dataset.close()
    dataset.linked_service._http.close.assert_called_once()


OTHER = "99999999-9999-4999-8999-999999999999"


@pytest.mark.parametrize(
    ("view", "read", "match"),
    [
        (
            f'SELECT * FROM "gold"."{OTHER}"',
            "SELECT * FROM platinum",
            "not one of its sources",
        ),
        (
            f'SELECT * FROM GOLD . "{OTHER}"',
            "SELECT * FROM platinum",
            "not one of its sources",
        ),
        (
            "SELECT * FROM public.users",
            "SELECT * FROM platinum",
            "not one of its sources",
        ),
        ("SELECT * FROM somewhere", "SELECT * FROM platinum", "not one of its sources"),
        (
            "SELECT * FROM read_csv('/etc/passwd')",
            "SELECT * FROM platinum",
            "not one of its sources",
        ),
        (
            "SELECT * FROM employees e, somewhere s",
            "SELECT * FROM platinum",
            "not one of its sources",
        ),
        (
            "SELECT * FROM employees) , x AS (SELECT 1",
            "SELECT * FROM platinum",
            "unbalanced",
        ),
        (
            "SELECT 1 FROM employees; SELECT 2",
            "SELECT * FROM platinum",
            "one SQL statement",
        ),
        (
            "SELECT 1 FROM employees /* open",
            "SELECT * FROM platinum",
            "unterminated comment",
        ),
        ("SELECT 'open FROM employees", "SELECT * FROM platinum", "unterminated quote"),
        ("DELETE FROM employees", "SELECT * FROM platinum", "cannot write or lock"),
        (
            "SELECT * FROM employees",
            "SELECT 1 -- FROM platinum",
            "must select from platinum",
        ),
        (
            "SELECT * FROM employees",
            f'SELECT * FROM platinum, "gold"."{OTHER}"',
            "not in the read",
        ),
        (
            "SELECT * FROM employees",
            "SELECT * FROM platinum,employees",
            "not in the read",
        ),
        (
            "SELECT * FROM employees",
            "SELECT * FROM platinum p JOIN public.users u ON true",
            "not in the read",
        ),
        ("SELECT * FROM employees", "DELETE FROM platinum", "cannot write or lock"),
    ],
)
def test_compile_closes_the_bypasses(view: str, read: str, match: str) -> None:
    """Quoted schemas, other schemas, table functions, and split statements are rejected."""
    with pytest.raises(ReadError, match=match):
        compile_platinum_query(view, read, [("employees", str(EMPLOYEES))])


def test_compile_binds_comma_joins_without_spaces() -> None:
    """Every table in a FROM list is bound, whatever the spacing."""
    sql = compile_platinum_query(
        "SELECT * FROM employees e,transactions t , (SELECT 1) x ,employees f",
        "SELECT * FROM platinum",
        _pair(),
    )
    assert sql.count("gold.") == 3
    assert f'gold."{TRANSACTIONS}" t' in sql


def test_compile_ignores_comments_and_quoted_text() -> None:
    """An alias in a comment, a string, or a quoted column is not a table reference."""
    sql = compile_platinum_query(
        "SELECT \"employees\" AS e, 'FROM employees' AS s -- don't FROM employees\nFROM employees /* JOIN employees */",
        "SELECT * FROM platinum -- FROM gold",
        [("employees", str(EMPLOYEES))],
    )
    assert sql.count(f'gold."{EMPLOYEES}"') == 1
    assert "-- don't FROM employees" in sql
    assert "'FROM employees'" in sql


def test_compile_keeps_a_column_named_like_a_source() -> None:
    """A column after SELECT's comma is not a table position."""
    sql = compile_platinum_query(
        "SELECT a, employees FROM employees",
        "SELECT * FROM platinum",
        [("employees", str(EMPLOYEES))],
    )
    assert sql.startswith("WITH platinum AS (\nSELECT a, employees FROM gold.")


def test_compile_allows_view_ctes_and_function_from() -> None:
    """A CTE the view defines is readable. EXTRACT(... FROM ...) is not a table."""
    sql = compile_platinum_query(
        "WITH recent AS (SELECT e.id, EXTRACT(year FROM e.created) AS y FROM employees e) "
        "SELECT * FROM recent WHERE y IS DISTINCT FROM 2020",
        "SELECT * FROM platinum",
        [("employees", str(EMPLOYEES))],
    )
    assert f'FROM gold."{EMPLOYEES}" e' in sql
    assert "FROM recent" in sql


def test_read_warns_when_only_the_view_has_order_by(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ORDER BY inside the view does not order the caller's SELECT."""
    dataset = _dataset(
        view=PlatinumViewSettings(sql="SELECT * FROM employees ORDER BY employee_id"),
        read=PlatinumReadSettings(sql="SELECT n FROM platinum"),
    )
    dataset.linked_service.connection.post.side_effect = [
        _response(_page([[1]], truncated=True)),
        _response(_page([[2]], truncated=False)),
    ]
    with caplog.at_level(logging.WARNING):
        dataset.read()
    assert caplog.text.count("without ORDER BY") == 1


@pytest.mark.parametrize("offset", ["abc", -3])
def test_read_rejects_a_corrupt_checkpoint_offset(offset: object) -> None:
    """A bad saved offset is a ReadError, not a ValueError."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": offset}}
    with pytest.raises(ReadError, match="offset"):
        dataset.read()


SRC = [("emp", "id1"), ("dept", "id2")]


@pytest.mark.parametrize(
    "view",
    [
        "select * from emp join dept on true, pg_user",
        "select * from emp e join dept d using (id), pg_user",
        "select * from emp join dept on true, only pg_user",
        "select * from (pg_user)",
        "select * from emp, (pg_user)",
        "select * from emp where exists (table pg_user)",
        "select * from emp union table pg_user",
        "(table pg_user)",
        'select * from gold."ID1"',
        'select * from "GOLD"."id1"',
        "select * into x from emp",
        "select * from emp for update",
        "select * from emp for no key update",
    ],
)
def test_view_rejects_reviewer_bypasses(view: str) -> None:
    """Join conditions, parenthesized names, TABLE, id case, INTO and locks."""
    with pytest.raises(ReadError):
        compile_platinum_query(view, "select * from platinum", SRC)


@pytest.mark.parametrize(
    "read",
    [
        "select * from platinum p join platinum q on true, pg_user",
        "select * from (pg_user) x, platinum",
        "select * from platinum join (pg_user) on true",
        "select * from platinum where exists (table pg_user)",
        "select * from platinum union table pg_user",
        "select * from platinum into x",
        "select * from platinum for update",
    ],
)
def test_read_rejects_reviewer_bypasses(read: str) -> None:
    """The same bypasses are closed in the caller's SELECT."""
    with pytest.raises(ReadError):
        compile_platinum_query("select * from emp", read, SRC)


@pytest.mark.parametrize(
    ("view", "read"),
    [
        ("select $$ from x $$ from emp", "select * from platinum"),
        ("select $tag$ ; $tag$ as s from emp", "select * from platinum"),
        ("select * from emp where a = E'\\''", "select * from platinum"),
        ("select E'a\\'b' as s from emp", "select * from platinum"),
        ("with c(a, b) as (select 1, 2) select * from c, emp", "select * from platinum"),
        ("select 1 from emp; -- done", "select * from platinum; -- done"),
        ("select * from (select 1) x, emp e", "select 1 from platinum"),
        ("select * from emp join dept on true, emp e2", "select * from platinum a join platinum b on true, platinum c"),
    ],
)
def test_compile_accepts_valid_sql_the_reviewer_tried(view: str, read: str) -> None:
    """Dollar quotes, E-strings, CTE column lists, trailing comments, ON-then-comma."""
    sql = compile_platinum_query(view, read, SRC)
    assert sql.startswith("WITH platinum AS (")


def test_trailing_semicolon_comment_is_cut_from_the_statement() -> None:
    """Nothing after the closing semicolon reaches fetch."""
    sql = compile_platinum_query("select 1 from emp; -- done", "select * from platinum; -- bye", SRC)
    assert "done" not in sql
    assert "bye" not in sql
    assert not sql.rstrip().endswith(";")


def test_nested_block_comments_are_rejected() -> None:
    """Engines disagree about nesting, so a nested comment could hide a table."""
    with pytest.raises(ReadError, match="Nested block comments"):
        compile_platinum_query("select 1 from emp /* a /* b */ c */", "select * from platinum", SRC)


def test_source_dataset_id_cannot_break_out_of_the_quoted_name() -> None:
    """The gold id is written inside double quotes, so a quote in it is rejected."""
    with pytest.raises(ReadError, match="not allowed"):
        compile_platinum_query("select 1 from emp", "select * from platinum", [("emp", 'a"b')])


@pytest.mark.parametrize(
    "view",
    [
        "with u as (update pg_user set a = 1 returning 1) select * from emp",
        "with d as (delete from emp using pg_user returning *) select * from d",
        "with i as (insert into emp select 1 returning *) select * from i",
        "select distinct from pg_user",
        "select * from (with pg_user as (select 1) select 1) q, pg_user",
        "select * from (select 1 from emp window a as (), pg_user as ()) q, pg_user",
        "with a as (select 1) select * from a, (select 1) q, pg_user",
    ],
)
def test_view_rejects_round_two_bypasses(view: str) -> None:
    """Data-modifying CTEs, SELECT DISTINCT FROM, and CTE names leaking out of their scope."""
    with pytest.raises(ReadError):
        compile_platinum_query(view, "select * from platinum", SRC)


def test_unquoted_gold_id_folds_case_like_the_engine() -> None:
    """An unquoted name folds to lower case, so it cannot match a mixed-case id."""
    with pytest.raises(ReadError, match="not one of its sources"):
        compile_platinum_query("select * from gold.MyId", "select * from platinum", [("emp", "MyId")])
    sql = compile_platinum_query('select * from gold."MyId"', "select * from platinum", [("emp", "MyId")])
    assert 'gold."MyId"' in sql


@pytest.mark.parametrize(
    "view",
    [
        "select * from emp where a is distinct from b",
        "select * from emp where a is not distinct from b",
        "select distinct on (a) a from emp",
        "select substring(a from 1 for no) from emp",
        "with a as (select 1), b as (select * from a) select * from b, emp",
        "select * from (with x as (select 1) select * from x) q, emp",
        "with recursive r(n) as (select 1 union all select n + 1 from r where n < 3) select * from r",
    ],
)
def test_view_still_accepts_ordinary_sql(view: str) -> None:
    """The scoped CTE and DISTINCT rules do not reject normal views."""
    compile_platinum_query(view, "select * from platinum", SRC)


def test_view_accepts_scalar_functions_named_like_write_words() -> None:
    """truncate(x, 2) is a function call. Only a bare write keyword is a statement."""
    compile_platinum_query("select truncate(a, 2), insert(b, 1, 2, 'x') from emp", "select * from platinum", SRC)
    with pytest.raises(ReadError, match="cannot write"):
        compile_platinum_query("with t as (truncate emp) select 1 from emp", "select * from platinum", SRC)


def _columns(*names: str) -> MagicMock:
    return _response({"sql": "x", "datasets": [], "columns": [{"name": name, "type": "BIGINT"} for name in names]})


def test_validate_view_runs_before_the_first_page() -> None:
    """Fetch binds the view first, reads no data, and the read follows."""
    dataset = _dataset(validate_view=True)
    post = dataset.linked_service.connection.post
    post.side_effect = [_columns("employee_id", "name"), _response(_page([[1]], truncated=False))]

    dataset.read()

    first, second = post.call_args_list
    assert first.kwargs["url"].endswith("/query/validate/")
    assert first.kwargs["json"]["sql"].endswith(")\nSELECT * FROM platinum")
    assert second.kwargs["url"].endswith("/query/")
    assert dataset.output["n"].tolist() == [1]


def test_validate_view_rejects_a_primary_key_that_is_not_a_view_column() -> None:
    """primary_key_fields must be columns of the view. No page is read."""
    dataset = _dataset(validate_view=True)
    post = dataset.linked_service.connection.post
    post.side_effect = [_columns("name", "amount")]

    with pytest.raises(ReadError, match=r"primary_key_fields.*employee_id"):
        dataset.read()

    assert post.call_count == 1


def test_validate_view_compares_column_names_without_case() -> None:
    """DuckDB column names are case-insensitive."""
    dataset = _dataset(validate_view=True)
    dataset.linked_service.connection.post.side_effect = [
        _columns("EMPLOYEE_ID"),
        _response(_page([[1]], truncated=False)),
    ]
    dataset.read()


def test_validate_view_maps_a_fetch_error_and_reads_no_page() -> None:
    """A rejected view fails as ReadError before any data request."""
    dataset = _dataset(validate_view=True)
    post = dataset.linked_service.connection.post
    post.side_effect = [ConnectionError(message="unknown dataset")]

    with pytest.raises(ReadError, match="unknown dataset"):
        dataset.read()

    assert post.call_count == 1


def test_validate_view_rejects_a_response_without_columns() -> None:
    """The validation body is checked, not trusted."""
    dataset = _dataset(validate_view=True)
    dataset.linked_service.connection.post.side_effect = [_response({"sql": "x"})]
    with pytest.raises(ReadError, match="no column list"):
        dataset.read()


def test_resumed_read_skips_validation() -> None:
    """A checkpoint means the statement was accepted once. Go straight to the page."""
    dataset = _dataset(validate_view=True)
    dataset.checkpoint = {"pagination": {"offset": 5}}
    post = dataset.linked_service.connection.post
    post.return_value = _response(_page([[6]], truncated=False))

    dataset.read()

    assert post.call_count == 1
    assert post.call_args.kwargs["url"].endswith("/query/")


def test_validate_view_is_on_by_default() -> None:
    """The setting defaults to validating, and can be turned off."""
    settings = AICPlatinumDatasetSettings(
        sources=_sources(),
        view=PlatinumViewSettings(sql=VIEW),
        primary_key_fields=["employee_id"],
    )
    assert settings.validate_view is True


def test_validation_error_keeps_status_and_details_and_clears_output() -> None:
    """A fetch 422 keeps its status code and details, and the old output is not left behind."""
    dataset = _dataset(validate_view=True)
    post = dataset.linked_service.connection.post
    post.side_effect = [
        _columns("employee_id"),
        _response(_page([[1]], truncated=False)),
        ConnectionError(message="column x not found", status_code=422, details={"field": "sql"}),
    ]
    dataset.read()
    assert dataset.output["n"].tolist() == [1]

    with pytest.raises(ReadError, match="column x not found") as caught:
        dataset.read()

    assert caught.value.status_code == 422
    assert caught.value.details == {"field": "sql"}
    assert dataset.output.empty


def test_checkpoint_with_offset_zero_still_validates() -> None:
    """Only an offset above zero skips validation."""
    dataset = _dataset(validate_view=True)
    dataset.checkpoint = {"pagination": {"offset": 0}}
    post = dataset.linked_service.connection.post
    post.side_effect = [_columns("employee_id"), _response(_page([[1]], truncated=False))]

    dataset.read()

    assert post.call_args_list[0].kwargs["url"].endswith("/query/validate/")
