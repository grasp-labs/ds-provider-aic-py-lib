AIC provider
============

The identity linked service sets AIC defaults on the HTTP protocol.
The protocol performs client-credentials and username/password sign-in.
The gold dataset posts SQL to the fetch API and does not write.

Identity linked service
-----------------------

``AICIdentityLinkedService`` is an ``HttpLinkedService``.

* ``auth_type="Bearer"`` posts ``username`` and ``password`` to
  ``https://auth.grasp-daas.com/auth/login/``. ``username`` is the account email.
* ``auth_type="OAuth2"`` uses client credentials against
  ``https://auth.grasp-daas.com/oauth/token/``. The token request sends
  ``client_id``, ``client_secret``, ``scope``, and ``grant_type``.

``connect()`` and ``test_connection()`` are the HTTP protocol methods.

Gold dataset
------------

``AICGoldDataset`` stores the published definition: ``publish_mode``,
``primary_key_fields``, ``ordering_field``, ``delete_field``, ``history_mode``,
and ``partition_keys``. Those fields are not applied as writes.

``read()`` requires ``settings.read.sql``. The statement names this dataset
as ``gold``. ``read()`` rewrites that name to this dataset id. A quoted
reference to another dataset is rejected here. Any other name is left to
the caller's fetch grants. The statement is posted to ``POST /query/``.
``FetchQueryDeserializer`` turns each response into a frame, and ``read()``
concatenates truncated pages into ``output``. On a resumed read, ``output``
holds only the pages from the saved offset; the caller keeps earlier pages.
Pass ``checkpoint["pagination"]["offset"]`` to continue, or an empty
checkpoint to read from the start. Keep the same SQL in settings. The
offset is not stored with the statement. A result that spans more than one
page needs ``ORDER BY``. Fetch does not keep a stable row order without it,
so later ``OFFSET`` pages can skip or repeat rows. ``read()`` logs a warning
when it continues such a query, and still returns the rows. Ordering does not
make pages consistent. Each page runs the whole statement again, and a gold
commit between two pages can give a result that mixes two versions of the
data. ``read()`` does not detect this yet. Checking dataset versions across
pages needs fetch to return them. A failure keeps
the pages read in that call and stores the next offset in
``checkpoint["pagination"]``. A truncated page with no rows to continue from
raises ``ReadError`` and leaves that checkpoint in place. A finished read
clears it.

``list()`` pages through ``GET /dataset/``.

``create``, ``update``, ``upsert``, ``delete``, ``purge``, and ``rename``
raise ``NotSupportedError``. ``serializer`` is ``None``.

Platinum dataset
----------------

``AICPlatinumDataset`` is a view over gold datasets. Gold stays one entity.
Joins belong in the view. Fetch still runs the query. The settings are the
whole definition:

* ``sources`` names each gold dataset and the alias the view SQL uses.
  ``read()`` rewrites that alias to ``gold."<dataset id>"``.
* ``view.sql`` is the SELECT that defines the relation.
* ``primary_key_fields`` is the grain of that relation. It is stored, not
  applied as an ``ORDER BY``.
* ``read.sql`` is the caller's SELECT. It names the relation ``platinum``.

Before the first page, ``read()`` asks fetch to bind the view with
``POST /query/validate/``. Fetch reads no rows for this, only file metadata. An unknown dataset
or column fails there, and every ``primary_key_fields`` entry must be a
column of the view. A resumed read skips this step. Set
``validate_view=False`` to turn it off.

``read()`` posts ``WITH platinum AS ( <view> ) <read>`` to ``POST /query/``
and follows truncated pages the same way a gold read does. ``list`` and the
mutation methods raise ``NotSupportedError``. The fetch catalog is listed
from a gold dataset.

A platinum dataset stores no data. Every ``read()`` is a live query against
fetch, run with the caller's own grants. The source checks in this library
catch a malformed definition early. They are not access control, which
belongs to fetch. The table references in a view are limited to its declared
gold datasets and the CTEs it defines, so it cannot read another platinum
view. Table functions such as ``read_csv``, ``INTO``, and row-locking
clauses are rejected here. Fetch parses every statement itself and allows
only listed functions, so this library does not check functions. The paging
limit above applies here too: a read that spans several pages can mix
dataset versions.

Examples
--------

Copy ``.env.example`` to ``.env``. The scripts construct the linked service
and dataset directly.

.. code-block:: bash

   uv run --extra dev python examples/03_dataset_gold_read.py
   uv run --extra dev python examples/06_dataset_platinum_read.py
