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
  ``read()`` binds that alias to ``gold."<dataset id>"``.
* ``view.sql`` is the SELECT that defines the relation.
* ``primary_key_fields`` is the grain of that relation. It is stored, not
  applied as an ``ORDER BY``.
* ``read.sql`` is the caller's SELECT. It names the relation ``platinum``.

The view names each source by its alias. ``read()`` binds every alias as a
CTE over ``gold."<dataset id>"`` inside the ``platinum`` definition, so the
view can use the aliases and a read cannot name them. This library does not
parse SQL. Fetch does.

Before the first page, ``read()`` asks fetch about the whole statement with
``POST /query/validate/``. Fetch reads file metadata for this, not rows. An
unknown dataset or column fails there. Fetch reports which datasets the
statement touches, and every one must be a declared source. On a fresh read
fetch is asked once more about the view alone, so that every
``primary_key_fields`` entry can be checked against its columns. Fetch
renames duplicate column names (``id``, ``id_1``), and the check sees the
renamed columns, so it does not prove a key is unambiguous. A resumed
read repeats the dataset check and skips the column check. A read may name a
declared gold dataset directly. This library cannot tell that apart from the
view's own use of it without parsing SQL, so it does not try.

``read()`` posts ``WITH platinum AS ( <view> ) <read>`` to ``POST /query/``
and follows truncated pages the same way a gold read does. ``list`` and the
mutation methods raise ``NotSupportedError``. The fetch catalog is listed
from a gold dataset.

A platinum dataset stores no data. Every ``read()`` is a live query against
fetch, run with the caller's own grants. The declared-source check keeps the
definition honest, so a view cannot read another platinum view. It is not
access control, which belongs to fetch. Fetch also decides what a statement
may do: one SELECT, listed functions only, no table functions. This library
does not repeat those checks. The paging limit above applies here too: a read
that spans several pages can mix dataset versions.

Examples
--------

Copy ``.env.example`` to ``.env``. The scripts construct the linked service
and dataset directly.

.. code-block:: bash

   uv run --extra dev python examples/03_dataset_gold_read.py
   uv run --extra dev python examples/06_dataset_platinum_read.py
