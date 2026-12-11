"""
**File:** ``06_dataset_platinum_read.py``
**Region:** ``examples/06_dataset_platinum_read``

Example 06: Read a platinum view over two small gold datasets.

Accounts (562 rows) and transactions (21,840 rows) join on ``account_id``.
``read()`` selects from that view. Credentials come from ``.env``.

Run from the repository root::

    uv run --extra dev python examples/06_dataset_platinum_read.py
"""

from __future__ import annotations

import logging
import os
from uuid import UUID, uuid4

from dotenv import load_dotenv
from ds_common_logger_py_lib import Logger

from ds_provider_aic_py_lib.dataset.datalake import (
    AICPlatinumDataset,
    AICPlatinumDatasetSettings,
    PlatinumGoldSource,
    PlatinumReadSettings,
    PlatinumViewSettings,
)
from ds_provider_aic_py_lib.linked_service.identity import (
    AICIdentityBearerAuthSettings,
    AICIdentityLinkedService,
    AICIdentityLinkedServiceSettings,
)

load_dotenv()
Logger.configure(level=logging.DEBUG)
logger = Logger.get_logger(__name__)

ACCOUNTS = UUID(os.environ["AIC_ACCOUNTS_DATASET_ID"])
TRANSACTIONS = UUID(os.environ["AIC_TRANSACTIONS_DATASET_ID"])


def main() -> None:
    """Read the account-transaction view."""
    linked_service = AICIdentityLinkedService(
        id=uuid4(),
        name="example-aic-identity",
        version="v1.0.0",
        settings=AICIdentityLinkedServiceSettings(
            bearer=AICIdentityBearerAuthSettings(
                username=os.environ["AIC_USERNAME"],
                password=os.environ["AIC_PASSWORD"],
            ),
        ),
    )
    dataset = AICPlatinumDataset(
        id=uuid4(),
        name="account-transactions",
        version="v1.0.0",
        linked_service=linked_service,
        settings=AICPlatinumDatasetSettings(
            sources=[
                PlatinumGoldSource(alias="accounts", dataset_id=ACCOUNTS),
                PlatinumGoldSource(alias="transactions", dataset_id=TRANSACTIONS),
            ],
            view=PlatinumViewSettings(
                sql=(
                    "SELECT a.account_id, a.account_code, a.account_name, "
                    "t.transaction_id, t.amount, t.currency "
                    "FROM accounts a "
                    "JOIN transactions t ON t.account_id = a.account_id"
                ),
            ),
            primary_key_fields=["transaction_id"],
            read=PlatinumReadSettings(
                sql="SELECT account_name, amount, currency FROM platinum ORDER BY account_id, transaction_id",
            ),
        ),
    )

    try:
        linked_service.connect()
        dataset.read()
        logger.info("Rows=%s", len(dataset.output))
        print(dataset.output)
    finally:
        dataset.close()


if __name__ == "__main__":
    main()
