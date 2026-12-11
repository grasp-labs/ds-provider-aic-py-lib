"""
**File:** ``__init__.py``
**Region:** ``ds_provider_aic_py_lib/dataset/datalake``

AIC gold dataset.

Example:
    >>> dataset = AICGoldDataset(
    ...     id=uuid.uuid4(),
    ...     name="employees",
    ...     version="1.0.0",
    ...     linked_service=linked_service,
    ...     settings=AICGoldDatasetSettings(
    ...         publish_mode=PublishMode.UPSERT,
    ...         primary_key_fields=["employee_id"],
    ...         history_mode=HistoryMode.SCD2,
    ...         partition_keys=[],
    ...         read=GoldReadSettings(sql="SELECT * FROM gold"),
    ...     ),
    ... )
    >>> dataset.read()
    >>> dataset.output
"""

from .gold import AICGoldDataset, AICGoldDatasetSettings, GoldListSettings, GoldReadSettings
from .platinum import (
    AICPlatinumDataset,
    AICPlatinumDatasetSettings,
    PlatinumGoldSource,
    PlatinumReadSettings,
    PlatinumViewSettings,
)

__all__ = [
    "AICGoldDataset",
    "AICGoldDatasetSettings",
    "AICPlatinumDataset",
    "AICPlatinumDatasetSettings",
    "GoldListSettings",
    "GoldReadSettings",
    "PlatinumGoldSource",
    "PlatinumReadSettings",
    "PlatinumViewSettings",
]
