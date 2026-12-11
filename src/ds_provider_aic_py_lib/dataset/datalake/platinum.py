"""
**File:** ``platinum.py``
**Region:** ``ds_provider_aic_py_lib/dataset/datalake/platinum``

Read-only view over AIC gold datasets, executed by the fetch API.

A gold dataset is one entity. A platinum dataset declares the gold
datasets it may read, the SELECT that joins them, and the grain of that
result. ``read()`` posts the caller's SELECT on top of that view.

A platinum dataset stores no data. Every ``read()`` is a live query against
fetch, run with the caller's own grants. This module does not parse SQL.
Fetch does, and it decides what a statement may do. Before the first page,
``read()`` asks fetch which datasets the statement touches
(``POST /query/validate/``) and fails if it reads a dataset the definition
does not declare. That keeps the declared sources true, so a platinum
dataset cannot read another platinum view, but it is not access control:
grants belong to fetch. A read may also name a declared gold dataset
directly. This module cannot tell that apart from the view's own use of it
without parsing SQL, which is left to fetch.
"""

from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar
from uuid import UUID

from ds_common_logger_py_lib import Logger
from ds_common_serde_py_lib import Serializable
from ds_resource_plugin_py_lib.common.resource.dataset import DatasetSettings, TabularDataset
from ds_resource_plugin_py_lib.common.resource.dataset.errors import ReadError
from ds_resource_plugin_py_lib.common.resource.errors import NotSupportedError, ResourceException
from ds_resource_plugin_py_lib.common.serde.serialize import PandasSerializer

from ...enums import ResourceType
from ...linked_service.identity import AICIdentityLinkedService
from ...serde.deserializer import FetchQueryDeserializer
from .utils.frame import concat
from .utils.sql import has_order_by, statement
from .utils.view import compile_platinum_query, declared_datasets, undeclared_datasets

logger = Logger.get_logger(__name__, package=True)

_FETCH_URL = "https://grasp-daas.com/api/fetch/v1"


@dataclass(kw_only=True)
class PlatinumGoldSource(Serializable):
    """One gold dataset a platinum view may read."""

    alias: str
    """Name used in ``view.sql``. Rewritten to ``gold."<dataset_id>"``."""

    dataset_id: UUID
    """Published gold dataset this alias reads."""


@dataclass(kw_only=True)
class PlatinumViewSettings(Serializable):
    """SELECT that defines this platinum instance."""

    sql: str
    """One statement. Join the declared source aliases. Fetch runs this inside the view."""


@dataclass(kw_only=True)
class PlatinumReadSettings(Serializable):
    """Query the caller runs on top of the view."""

    sql: str
    """One SELECT. Name the view ``platinum``."""

    fresh: bool = False
    """Send ``Cache-Control: no-cache`` when true."""


@dataclass(kw_only=True)
class AICPlatinumDatasetSettings(DatasetSettings):
    """Full definition of one platinum view and the query a caller runs on it."""

    url: str = _FETCH_URL
    """Fetch API base URL."""

    sources: list[PlatinumGoldSource]
    """Gold datasets this view may read. No other dataset is part of the definition."""

    view: PlatinumViewSettings
    """Relation this dataset exposes. Joins belong here, not in ``read``."""

    primary_key_fields: list[str]
    """Grain of the view. Stored on the definition. Not applied as a write or an ORDER BY."""

    read: PlatinumReadSettings | None = None
    """SELECT over ``platinum``. Required when reading."""


AICPlatinumDatasetSettingsType = TypeVar("AICPlatinumDatasetSettingsType", bound=AICPlatinumDatasetSettings)
AICIdentityLinkedServiceType = TypeVar("AICIdentityLinkedServiceType", bound=AICIdentityLinkedService[Any])


@dataclass(kw_only=True)
class AICPlatinumDataset(
    TabularDataset[
        AICIdentityLinkedServiceType,
        AICPlatinumDatasetSettingsType,
        PandasSerializer,
        FetchQueryDeserializer,
    ],
    Generic[AICIdentityLinkedServiceType, AICPlatinumDatasetSettingsType],
):
    """Read-only platinum view. Mutation and catalog listing are not supported."""

    linked_service: AICIdentityLinkedServiceType
    settings: AICPlatinumDatasetSettingsType

    serializer: PandasSerializer | None = None
    """Unused. Platinum is read-only."""

    deserializer: FetchQueryDeserializer = field(default_factory=FetchQueryDeserializer)
    """Materializes one fetch query page."""

    @property
    def type(self) -> ResourceType:
        """Resource type discriminator."""
        return ResourceType.DATASET_PLATINUM

    @property
    def supports_checkpoint(self) -> bool:
        """A failed read keeps the next offset in ``checkpoint['pagination']``."""
        return True

    def read(self) -> None:
        """Post the view and the caller's SELECT, and assign this call's result to ``output``.

        The statement sent to fetch is ``WITH platinum AS ( <view> ) <read>``,
        where each source alias is a CTE over ``gold."<dataset id>"`` inside
        ``platinum``. Before the first page, fetch is asked what the statement
        reads (see ``_validate``). Fetch stops
        a response at 100_000 rows or 8 MiB, and this call follows truncated
        pages. On a resumed read, ``output`` holds only the pages from the
        saved offset; the caller keeps earlier pages. Keep the same view and
        read SQL in settings. The offset is not stored with the statement.

        Later pages use ``OFFSET``. Fetch does not keep a stable row order
        unless the read has ``ORDER BY``. A read that continues without
        ``ORDER BY`` logs a warning and still returns the rows.

        Raises:
            ReadError: The view, the read, or a page fetch breaks the contract.
        """
        self.output = concat([])
        if self.settings.read is None or not self.settings.read.sql.strip():
            raise ReadError(message="SQL is required.")

        sql = compile_platinum_query(
            self.settings.view.sql,
            self.settings.read.sql,
            [(source.alias, str(source.dataset_id)) for source in self.settings.sources],
        )
        offset = 0
        saved = self.checkpoint.get("pagination")
        if isinstance(saved, dict):
            try:
                offset = int(saved.get("offset", 0) or 0)
            except (TypeError, ValueError) as exc:
                raise ReadError(message="The saved pagination offset is not a number.") from exc
            if offset < 0:
                raise ReadError(message="The saved pagination offset is negative.")
        ordered = has_order_by(self.settings.read.sql)
        self._validate(sql, columns=offset == 0)

        frames = []
        warned = False
        try:
            while True:
                if offset > 0 and not warned and not ordered:
                    logger.warning(
                        "Read continues at OFFSET %s without ORDER BY. "
                        "Fetch does not keep a stable row order, so pages can skip or repeat rows.",
                        offset,
                    )
                    warned = True
                body = self._query(statement(sql, offset))
                frames.append(self.deserializer(body))
                if not self.deserializer.get_next(body):
                    break
                cursor = self.deserializer.get_end_cursor(body, offset=offset)
                if cursor is None:
                    raise ReadError(message="Fetch truncated the result but returned no rows to continue from.")
                offset = int(cursor)
                self.checkpoint["pagination"] = {"offset": offset}
        except Exception as exc:
            self.output = concat(frames)
            if isinstance(exc, ReadError):
                raise
            raise ReadError(message=str(exc)) from exc

        self.output = concat(frames)
        self.checkpoint.pop("pagination", None)

    def list(self) -> None:
        """A platinum dataset is one view. List the catalog from a gold dataset."""
        raise NotSupportedError("Method list is not supported by AIC platinum dataset.")

    def create(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method create is not supported by AIC platinum dataset.")

    def update(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method update is not supported by AIC platinum dataset.")

    def upsert(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method upsert is not supported by AIC platinum dataset.")

    def delete(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method delete is not supported by AIC platinum dataset.")

    def purge(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method purge is not supported by AIC platinum dataset.")

    def rename(self) -> None:
        """Platinum is a view over gold. This provider does not publish it."""
        raise NotSupportedError("Method rename is not supported by AIC platinum dataset.")

    def close(self) -> None:
        """Release the identity session."""
        self.linked_service.close()

    def _validate(self, sql: str, *, columns: bool) -> None:
        """Ask fetch what the statement touches, before any page is read.

        Fetch reads file metadata, not rows. It rejects an unknown dataset or
        column and answers the datasets the statement reads. Those must all be
        declared sources. On a fresh read, with ``columns``, every
        ``primary_key_fields`` entry must also be a column of the view. A
        resumed read repeats the dataset check, because the settings may have
        changed since the checkpoint, and skips the column check.
        """
        sources = [(source.alias, str(source.dataset_id)) for source in self.settings.sources]
        reported = self._describe(sql).get("datasets")
        if not isinstance(reported, list) or not all(isinstance(name, str) for name in reported):
            raise ReadError(message="Fetch validation returned no dataset list.")
        extra = undeclared_datasets(reported, declared_datasets(sources))
        if extra:
            raise ReadError(message=f"The statement reads datasets it does not declare: {', '.join(extra)}.")
        if columns and self.settings.primary_key_fields:
            view_sql = compile_platinum_query(self.settings.view.sql, "SELECT * FROM platinum", sources)
            found = self._describe(view_sql).get("columns")
            if not isinstance(found, list):
                raise ReadError(message="Fetch validation returned no column list.")
            names = {str(column.get("name", "")).lower() for column in found if isinstance(column, dict)}
            missing = [field for field in self.settings.primary_key_fields if field.lower() not in names]
            if missing:
                raise ReadError(message=f"primary_key_fields are not columns of the view: {', '.join(missing)}.")

    def _describe(self, sql: str) -> dict[str, Any]:
        return self._post("/query/validate/", sql, self._headers(fresh=False))

    def _query(self, sql: str) -> dict[str, Any]:
        fresh = bool(self.settings.read and self.settings.read.fresh)
        return self._post("/query/", sql, self._headers(fresh))

    def _post(self, path: str, sql: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            response = self.linked_service.connection.post(
                url=f"{self.settings.url.rstrip('/')}{path}",
                json={"sql": sql},
                headers=headers,
            )
        except ResourceException as exc:
            raise ReadError(message=exc.message, status_code=exc.status_code, details=exc.details) from exc
        body = response.json()
        if not isinstance(body, dict):
            raise ReadError(message="Fetch returned a JSON value that is not an object.")
        return body

    def _headers(self, fresh: bool) -> dict[str, str]:
        headers = {"Accept-Encoding": "gzip"}
        if fresh:
            headers["Cache-Control"] = "no-cache"
        return headers
