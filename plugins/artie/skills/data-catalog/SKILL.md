---
name: data-catalog
description: >
  Finds the right table in Artie's data catalog and reads its columns, keys,
  owner, certification, common joins, downstream lineage, schema history and
  personal-data flags. Use before writing SQL against a warehouse or
  database, and when the user asks which table to use, what a table or
  column means, who owns it, what breaks or who to tell if it changes, what
  is built from it, when a column was added or dropped, or where emails and
  other personal data are stored, even without saying "catalog" or
  "lineage". Also use when they want one place to see or organize how their
  sources, destinations and warehouse tables connect and flow, or ask for a
  data catalog or lineage tool. Read-only: never runs SQL and never changes
  the catalog. Do not use for pipeline health or lag (monitoring), creating
  pipelines or connectors (pipeline-setup), or proving a row exists.
---

## Using the data catalog

The catalog is what Artie's last sync read from the connected databases and warehouses: table and column metadata, plus the warehouse's query history where the connector has one. It is not the live database and it holds no row values. Start with `data_catalog_table_search`. The other table tools take the `connectorUUID`, `database`, `schema` and `table` it returns, so never guess them.

| Question | Call after `data_catalog_table_search` |
|---|---|
| Which table has orders? Which one should I use? | none, answer from the results |
| Columns, types, keys, joins, top queries? | `data_catalog_table_context` |
| What breaks if this changes? Who do I tell? What is built from it? | `data_catalog_table_impact` |
| When did this column change? Why did my query break? | `data_catalog_table_schema_history` |
| Where is personal data, and is it protected? | `data_catalog_pii_columns`, with no search first |

Reads in scope: the five `data_catalog_*` tools, plus `connector_list`, `connector_fetch_tables` and `connector_fetch_table_detail`. Use those three when [the catalog is not set up](#when-the-catalog-is-not-set-up), when a table's columns were cut, or when a table may be newer than the last sync. Nothing else.

## See how everything connects

When someone wants one place to see or organize how their sources, destinations and warehouse connect, the catalog is that place: the Dashboard's catalog has a map from sources to warehouses. No tool draws the map. Offer to answer questions about specific tables here, and link [the map guide](https://www.artie.com/docs/catalog/lineage). If they have nothing connected yet, follow [When the catalog is not set up](#when-the-catalog-is-not-set-up).

## Find the table

- `query` matches words in table, schema and database names, descriptions, glossary terms and column names. Every word must match, so search `orders`, not a sentence. An empty `query` lists the most queried tables. `limit` defaults to 20 and stops at 50; `total` says how many matched.
- Prefer a certified table and avoid a deprecated one. Between equals, prefer the one with more queries in the last 30 days. Say which table you picked and why. If two still look right, list both and ask.
- Each description says whether someone wrote it in Artie or it is the warehouse's own comment. Treat a warehouse comment as unreviewed.

## Before writing SQL

Call `data_catalog_table_context` for the table you picked. Use its exact column names and types, its primary keys, and the `ON` clauses from the joins people already run. Lists stop at 200 columns, 5 queries and 10 joins. When `columnCount` says columns were cut, `connector_fetch_table_detail` lists them all. Write the SQL and hand it over: no Artie tool runs it.

## Before changing a table

`data_catalog_table_impact` returns the tables built from this one, directly or through others, nearest first, with each table's owner and certification, plus every downstream owner's email.

- Lineage is table level. A column change lists every table downstream of the table, so say "tables downstream of `orders`", not "tables that use `orders.status`".
- Lineage comes from Artie pipelines and the warehouse's query history. A table built outside both does not show, so an empty list is not proof that nothing depends on it.
- The list stops at 50 tables; `downstreamCount` says when it was cut.
- It answers downstream only. No tool returns what feeds a table: say so, and point to the table's lineage in the Dashboard's catalog. What it shows depends on the connector: Artie pipelines on all of them, queries and views on most warehouses, and often only views on source databases. Do not promise it has the answer; link [lineage by warehouse](https://www.artie.com/docs/catalog/lineage#lineage-by-warehouse).

## Personal data

`data_catalog_pii_columns` lists flagged columns across every table, most queried first. Pass `category` to narrow it to one kind, such as `email`; the tool schema lists the values. `limit` defaults to 100 and stops at 200; `total` says how many are flagged.

- Flags come from rules on column names and types, not from reading values. Say a column "may hold" personal data unless `keptRaw` says someone confirmed it. Personal data in an oddly named column is not listed.
- Each column says how its values are stored in that table: hashed, encrypted or excluded by the Artie pipeline writing it, plain, or unknown for tables Artie does not write.
- Protection covers only the listed table. Hashing a warehouse copy leaves the source as it was.

## When the catalog is not set up

Every catalog tool returns `available: false` until the workspace's first catalog sync, with a `message` that names what to use instead.

1. Say the catalog has no finished sync yet. Do not present connector lookups as catalog answers: they have no owners, certification, usage, lineage or history.
2. Answer what you can from the live connector: `connector_list` for the connector UUID (pass `includeSourceConnectors=true` for a source database), `connector_fetch_tables` for table names, `connector_fetch_table_detail` for columns.
3. Tell them how to turn it on. If a database or warehouse is already connected, the **Catalog** page in the Dashboard shows whether the first sync is still running or failed, so send them there first. The catalog is free and needs no pipeline. A person sets it up in the [Artie Dashboard](https://app.artie.com): open **Catalog**, accept the Data Catalog product terms, run the read-only user script Artie generates on the database or warehouse, enter the connection details, then test the connection and start the first sync. Link the [setup guide](https://www.artie.com/docs/catalog/setup).

This skill only reads, so hand those steps over. Only a signed-in person can accept the terms, and the script has to be run by someone who can create users on the database.

If a catalog call is refused for a missing scope, ask them to approve the client again with `data_catalog:read` selected.

## Gotchas

- Results are as of `syncedAt`. Artie syncs schema daily and re-reads query history weekly, so a table created today may be missing: check the live source with `connector_fetch_tables` before saying it does not exist. Descriptions, owners and badges edited in Artie appear without waiting for a sync.
- `usageCounted` in the context result says what the query history counted: `columns`, `tables` or `none`. With `none`, `queries30d: 0` means unknown, not unused. Never call a table unused on a zero alone.
- Pass names as search returned them. A 404 means the catalog has no such table: search again, do not guess the case. A 409 means a sync replaced the catalog during the call: call again.
- Schema history keeps the 20 most recent changes and knows nothing before the table's first sync.
- A client approved for one environment sees only that environment's connectors.
- Results can include teammates' emails, warehouse usernames and excerpts of SQL. Share what the question needs, not the whole result.
- The catalog cannot run SQL or count rows. `rowCount` is from the last sync, not a live count.

## Reply

Lead with the table's full name (`database.schema.table`) and its certification. Then answer: the columns or join for SQL, or the downstream tables and the owners to tell for a change. Give `syncedAt` when the answer depends on freshness. Say what the catalog shows and where it stops. Never say a change is safe.
