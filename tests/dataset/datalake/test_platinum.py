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
from ds_provider_aic_py_lib.dataset.datalake.utils.view import (
    compile_platinum_query,
    declared_datasets,
    undeclared_datasets,
)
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


def _validation(datasets: list[str] | None = None, columns: tuple[str, ...] = ("employee_id", "name", "amount")) -> MagicMock:
    """What fetch answers to ``POST /query/validate/``."""
    names = [f"gold.{EMPLOYEES}", f"gold.{TRANSACTIONS}"] if datasets is None else datasets
    return _response({"sql": "x", "datasets": names, "columns": [{"name": c, "type": "BIGINT"} for c in columns]})


def _wire(dataset: AICPlatinumDataset, *pages: object, validations: list[object] | None = None) -> list[str]:
    """Route fetch calls. Validate calls get ``validations`` (default: a valid view). Query calls get ``pages`` in order.

    An item that is an exception is raised. Returns the URL paths called, in order.
    """
    queue = list(pages)
    checks = list(validations) if validations is not None else None
    paths: list[str] = []

    def post(**kwargs: object) -> object:
        url = str(kwargs["url"])
        paths.append(url.rsplit("/query", 1)[1])
        validating = url.endswith("/query/validate/")
        item = (checks.pop(0) if checks else _validation()) if validating else queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    dataset.linked_service.connection.post.side_effect = post
    return paths


def _sent(dataset: AICPlatinumDataset) -> list[tuple[str, str]]:
    """``(path, sql)`` for every call made."""
    return [
        (str(call.kwargs["url"]).rsplit("/query", 1)[1], str(call.kwargs["json"]["sql"]))
        for call in dataset.linked_service.connection.post.call_args_list
    ]


def _dataset(**overrides: object) -> AICPlatinumDataset:
    read = overrides.pop("read", PlatinumReadSettings(sql=READ))
    view = overrides.pop("view", PlatinumViewSettings(sql=VIEW))
    sources = overrides.pop("sources", _sources())
    settings = AICPlatinumDatasetSettings(
        sources=sources,  # type: ignore[arg-type]
        view=view,  # type: ignore[arg-type]
        primary_key_fields=overrides.pop("primary_key_fields", ["employee_id"]),  # type: ignore[arg-type]
        read=read,  # type: ignore[arg-type]
    )
    return AICPlatinumDataset(
        id=UUID("33333333-3333-4333-8333-333333333333"),
        name="employee-spend",
        version="v1.0.0",
        linked_service=_service(),
        settings=settings,
    )


BOUND = f'"employees" AS (SELECT * FROM gold."{EMPLOYEES}"), "transactions" AS (SELECT * FROM gold."{TRANSACTIONS}")'


def test_compile_binds_sources_as_ctes_around_the_view() -> None:
    """Each alias is a CTE inside platinum. The view and the read are sent as written."""
    sql = compile_platinum_query(VIEW, READ, _pair())
    assert sql == f"WITH platinum AS (\nWITH {BOUND}\nSELECT * FROM (\n{VIEW}\n) AS v\n)\n{READ}"


def test_compile_quotes_the_alias_so_a_keyword_can_be_one() -> None:
    """order is a keyword. Quoted in the CTE, fetch matches the view's use of it without case."""
    sql = compile_platinum_query('SELECT * FROM "order"', "SELECT * FROM platinum", [("order", str(EMPLOYEES))])
    assert f'WITH "order" AS (SELECT * FROM gold."{EMPLOYEES}")' in sql


def test_compile_gives_a_trailing_view_comment_its_own_line() -> None:
    """A comment at the end of the view cannot swallow the closing parenthesis."""
    sql = compile_platinum_query("SELECT 1 FROM employees -- note", "SELECT * FROM platinum", _pair())
    assert "-- note\n) AS v" in sql


def test_compile_strips_trailing_semicolons() -> None:
    """One trailing semicolon on the view or the read is dropped."""
    sql = compile_platinum_query("SELECT 1 FROM employees;", "SELECT * FROM platinum;", _pair())
    assert ";" not in sql


@pytest.mark.parametrize(
    ("view", "read", "sources", "match"),
    [
        ("", READ, _pair(), "view SQL is required"),
        (VIEW, "  ", _pair(), "SQL is required"),
        (VIEW, READ, [], "at least one gold source"),
        (VIEW, READ, [("gold", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("Platinum", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("1bad", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("a b", str(EMPLOYEES))], "cannot be used"),
        (VIEW, READ, [("employees", str(EMPLOYEES)), ("Employees", str(TRANSACTIONS))], "more than once"),
        (VIEW, READ, [("employees", "  ")], "needs a gold dataset id"),
        (VIEW, READ, [("employees", 'a"b')], "not allowed"),
        (VIEW, READ, [("employees", "a b")], "not allowed"),
    ],
)
def test_compile_rejects_an_unusable_alias_or_id(view: str, read: str, sources: list[tuple[str, str]], match: str) -> None:
    """The alias and the dataset id are written into the statement, so they must be plain."""
    with pytest.raises(ReadError, match=match):
        compile_platinum_query(view, read, sources)


def test_declared_and_undeclared_datasets_compare_without_case() -> None:
    """Fetch reports lower-case names. Declared ids may have any case."""
    declared = declared_datasets([("emp", "ABCDEF12-0000-4000-8000-000000000000")])
    assert declared == {"gold.abcdef12-0000-4000-8000-000000000000"}
    assert undeclared_datasets(["GOLD.abcdef12-0000-4000-8000-000000000000"], declared) == []
    assert undeclared_datasets(["gold.zzz", "public.users", "gold.zzz"], declared) == ["gold.zzz", "public.users"]


def test_read_posts_the_wrapped_statement() -> None:
    """Fetch is validated twice, then asked for the rows with the same statement."""
    dataset = _dataset()
    paths = _wire(dataset, _response(_page([[1]], truncated=False)))

    dataset.read()

    assert paths == ["/validate/", "/validate/", "/"]
    statement_check, view_check, query = _sent(dataset)
    assert statement_check[1] == query[1] == compile_platinum_query(VIEW, READ, _pair())
    assert view_check[1] == compile_platinum_query(VIEW, "SELECT * FROM platinum", _pair())
    assert dataset.output["n"].tolist() == [1]
    assert "pagination" not in dataset.checkpoint
    assert dataset.operation.success is True


def test_read_requires_sql() -> None:
    """read() does not invent a statement."""
    dataset = _dataset(read=None)
    with pytest.raises(ReadError, match="SQL is required"):
        dataset.read()


def test_read_warns_when_later_pages_have_no_order_by(caplog: pytest.LogCaptureFixture) -> None:
    """A multi-page read without ORDER BY warns once and still returns the rows."""
    dataset = _dataset(read=PlatinumReadSettings(sql="SELECT name FROM platinum"))
    _wire(dataset, _response(_page([[1]], truncated=True)), _response(_page([[2]], truncated=False)))

    with caplog.at_level(logging.WARNING):
        dataset.read()

    assert dataset.output["n"].tolist() == [1, 2]
    assert caplog.text.count("without ORDER BY") == 1
    assert dataset.checkpoint.get("pagination") is None


def test_read_warns_when_only_the_view_has_order_by(caplog: pytest.LogCaptureFixture) -> None:
    """An ORDER BY inside the view does not order the caller's SELECT."""
    dataset = _dataset(
        view=PlatinumViewSettings(sql="SELECT * FROM employees ORDER BY employee_id"),
        read=PlatinumReadSettings(sql="SELECT n FROM platinum"),
    )
    _wire(dataset, _response(_page([[1]], truncated=True)), _response(_page([[2]], truncated=False)))
    with caplog.at_level(logging.WARNING):
        dataset.read()
    assert caplog.text.count("without ORDER BY") == 1


def test_read_keeps_partial_output_when_a_later_page_fails() -> None:
    """A failed later page leaves the rows already fetched and the next offset."""
    dataset = _dataset()
    _wire(dataset, _response(_page([[3]], truncated=True)), ConnectionError(message="fetch down"))

    with pytest.raises(ReadError, match="fetch down"):
        dataset.read()

    assert dataset.output["n"].tolist() == [3]
    assert dataset.checkpoint["pagination"] == {"offset": 1}
    assert dataset.operation.success is False


def test_read_raises_when_a_truncated_page_has_no_rows() -> None:
    """A truncated page with no continuation fails and keeps the checkpoint."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": 4}}
    _wire(dataset, _response(_page([], truncated=True)))

    with pytest.raises(ReadError, match="no rows to continue"):
        dataset.read()

    assert dataset.checkpoint["pagination"] == {"offset": 4}
    assert "OFFSET 4" in _sent(dataset)[-1][1]


def test_fresh_read_sends_cache_control() -> None:
    """fresh asks fetch to skip its cache for the data request."""
    dataset = _dataset(read=PlatinumReadSettings(sql=READ, fresh=True))
    _wire(dataset, _response(_page([[1]], truncated=False)))

    dataset.read()

    headers = dataset.linked_service.connection.post.call_args.kwargs["headers"]
    assert headers["Cache-Control"] == "no-cache"


def test_read_wraps_a_bad_later_page_and_keeps_earlier_rows() -> None:
    """A page that cannot be deserialized is still a ReadError after partial output."""
    dataset = _dataset()
    _wire(
        dataset,
        _response(_page([[1]], truncated=True)),
        _response({"columns": [{"name": "n", "type": "BIGINT"}], "rows": "nope", "truncated": False, "row_count": 0}),
    )

    with pytest.raises(ReadError, match="rows"):
        dataset.read()

    assert dataset.output["n"].tolist() == [1]
    assert dataset.checkpoint["pagination"] == {"offset": 1}


def test_read_rejects_a_non_object_body() -> None:
    """Fetch must return a JSON object."""
    dataset = _dataset()
    response = MagicMock()
    response.json.return_value = []
    _wire(dataset, response)

    with pytest.raises(ReadError, match="not an object"):
        dataset.read()


@pytest.mark.parametrize("offset", ["abc", -3])
def test_read_rejects_a_corrupt_checkpoint_offset(offset: object) -> None:
    """A bad saved offset is a ReadError, not a ValueError."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": offset}}
    with pytest.raises(ReadError, match="offset"):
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


def test_statement_reading_an_undeclared_dataset_fails_before_any_page() -> None:
    """Fetch reports every dataset the statement touches. An extra one is not a declared source."""
    other = "gold.99999999-9999-4999-8999-999999999999"
    dataset = _dataset()
    paths = _wire(dataset, validations=[_validation(datasets=[f"gold.{EMPLOYEES}", other])])

    with pytest.raises(ReadError, match=r"does not declare.*99999999"):
        dataset.read()

    assert paths == ["/validate/"]
    assert dataset.output.empty


@pytest.mark.parametrize("name", ["public.users", "silver.abc", "gold.zzz"])
def test_any_other_dataset_name_is_undeclared(name: str) -> None:
    """Schemas other than the declared gold ids are caught from fetch's own answer."""
    dataset = _dataset()
    _wire(dataset, validations=[_validation(datasets=[name])])
    with pytest.raises(ReadError, match="does not declare"):
        dataset.read()


def test_dataset_names_from_fetch_compare_without_case() -> None:
    """Fetch lower-cases names. A declared id in capitals still matches."""
    dataset = _dataset()
    _wire(
        dataset,
        _response(_page([[1]], truncated=False)),
        validations=[_validation(datasets=[f"GOLD.{EMPLOYEES}".upper()]), _validation()],
    )
    dataset.read()
    assert dataset.output["n"].tolist() == [1]


def test_primary_key_must_be_a_view_column() -> None:
    """primary_key_fields must be columns of the view. No page is read."""
    dataset = _dataset()
    paths = _wire(dataset, validations=[_validation(), _validation(columns=("name", "amount"))])

    with pytest.raises(ReadError, match=r"primary_key_fields.*employee_id"):
        dataset.read()

    assert paths == ["/validate/", "/validate/"]


def test_without_primary_key_fields_the_view_is_not_described() -> None:
    """The view-only call exists only to check the key columns."""
    dataset = _dataset(primary_key_fields=[])
    paths = _wire(dataset, _response(_page([[1]], truncated=False)))

    dataset.read()

    assert paths == ["/validate/", "/"]


def test_primary_key_columns_compare_without_case() -> None:
    """DuckDB column names are case-insensitive."""
    dataset = _dataset()
    _wire(dataset, _response(_page([[1]], truncated=False)), validations=[_validation(), _validation(columns=("EMPLOYEE_ID",))])
    dataset.read()


def test_validation_error_keeps_status_and_details_and_clears_output() -> None:
    """A fetch 422 keeps its status code and details, and the old output is not left behind."""
    dataset = _dataset()
    _wire(dataset, _response(_page([[1]], truncated=False)))
    dataset.read()
    assert dataset.output["n"].tolist() == [1]

    _wire(dataset, validations=[ConnectionError(message="column x not found", status_code=422, details={"field": "sql"})])
    with pytest.raises(ReadError, match="column x not found") as caught:
        dataset.read()

    assert caught.value.status_code == 422
    assert caught.value.details == {"field": "sql"}
    assert dataset.output.empty


@pytest.mark.parametrize(
    "body",
    [{"sql": "x", "columns": []}, {"sql": "x", "datasets": "gold.x", "columns": []}, {"sql": "x", "datasets": [1], "columns": []}],
)
def test_validation_without_a_dataset_list_is_rejected(body: dict[str, object]) -> None:
    """The validation body is checked, not trusted."""
    dataset = _dataset()
    _wire(dataset, validations=[_response(body)])
    with pytest.raises(ReadError, match="no dataset list"):
        dataset.read()


def test_validation_without_a_column_list_is_rejected() -> None:
    """The columns are needed for the primary key check."""
    dataset = _dataset()
    _wire(dataset, validations=[_validation(), _response({"sql": "x", "datasets": []})])
    with pytest.raises(ReadError, match="no column list"):
        dataset.read()


def test_resumed_read_checks_the_datasets_but_not_the_columns() -> None:
    """Settings may change between runs, so the declared-source check repeats. The key columns are not re-read."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": 5}}
    paths = _wire(dataset, _response(_page([[6]], truncated=False)))

    dataset.read()

    assert paths == ["/validate/", "/"]


def test_resumed_read_rejects_an_undeclared_dataset() -> None:
    """A checkpoint is not a pass: the statement is checked again before the next page."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": 5}}
    paths = _wire(dataset, validations=[_validation(datasets=["public.users"])])

    with pytest.raises(ReadError, match="does not declare"):
        dataset.read()

    assert paths == ["/validate/"]
    assert dataset.checkpoint["pagination"] == {"offset": 5}


def test_checkpoint_with_offset_zero_still_validates() -> None:
    """Only an offset above zero skips validation."""
    dataset = _dataset()
    dataset.checkpoint = {"pagination": {"offset": 0}}
    paths = _wire(dataset, _response(_page([[1]], truncated=False)))

    dataset.read()

    assert paths == ["/validate/", "/validate/", "/"]
