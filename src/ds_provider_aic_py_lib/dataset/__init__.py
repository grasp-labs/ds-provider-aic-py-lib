"""
**File:** ``__init__.py``
**Region:** ``ds_provider_aic_py_lib/dataset``

Datasets for AIC, grouped by domain. Datalake holds the fetch datasets.
"""

from .datalake import (
    AICGoldDataset,
    AICGoldDatasetSettings,
    AICPlatinumDataset,
    AICPlatinumDatasetSettings,
    GoldListSettings,
    GoldReadSettings,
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
