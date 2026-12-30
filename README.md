# artie-mcp

Artie's MCP service is for human-in-the-loop coding agents. Tool selection is focused on setting up and monitoring CDC pipelines, connector metadata, searching Artie's data catalog (tables, owners, lineage, schema history and personal-data flags), Managed and BYOC Kafka clusters and topics, Snowflake Eco Mode schedules, and infrastructure operations — not every Dashboard or API action.

This remote MCP server is middleware to the [Artie API](https://www.artie.com/docs/api/overview). Artie Dashboard remains authoritative for identity, grants, environment binding, scopes, audit, and resource authorization.

## Free data catalog for agents

The five `data_catalog_*` tools are read-only and free. An agent uses them to find the right table, read its columns, owner and common joins, see which tables a change would break, check when a column changed, and list columns that may hold personal data, before it writes SQL. They read the last catalog sync and never run SQL against your database.

| Tool | Answers |
| --- | --- |
| `data_catalog_table_search` | Which table has orders? Which one should I use? |
| `data_catalog_table_context` | What are its columns, keys, owner and common joins? |
| `data_catalog_table_impact` | What breaks if this table changes, and who do I tell? |
| `data_catalog_table_schema_history` | When was this column added, dropped or retyped? |
| `data_catalog_pii_columns` | Where is personal data stored, and is it protected? |

Artie Catalog does not need an Artie pipeline: [connect a database or warehouse](https://www.artie.com/docs/catalog/setup), then see [Use the Artie Catalog with AI agents](https://www.artie.com/docs/catalog/agents). On tables an Artie pipeline writes, the catalog also shows whether the sync is fresh or lagging.

## Getting Started

OAuth is the supported auth path. Point an OAuth-capable client (Claude Code, Cursor, Codex, and similar) at the server URL. The client discovers AuthKit from protected-resource metadata and signs you in. Artie API keys are not accepted.

The first tool call may return a link to the Artie Dashboard instead of a result. Open it, choose the environment and permissions, approve, then run the request again. The link carries the approval code and expires about 10 minutes after it is first issued. Until then a retry returns the same link; after that, calling a tool again gives a new one.

Use the hosted service:

<https://mcp.artie.com>

Client setup, OAuth, and what the tools can do: [MCP documentation](https://www.artie.com/docs/api/mcp).

This repository is the source for that hosted integration. Running the process yourself is not a supported Artie product.

### Claude Code plugin

Install as a Claude Code plugin so the Artie subagent comes with the MCP connection:

```shell
claude plugin marketplace add artie-labs/artie-mcp
claude plugin install artie@artie-mcp
```

That registers `https://mcp.artie.com/mcp` and the Artie subagent.

### Cursor

Add the marketplace from this repository (`.cursor-plugin/marketplace.json`) and install the `artie` plugin, or add the server directly:

```json
{
  "mcpServers": {
    "artie": {
      "url": "https://mcp.artie.com/mcp"
    }
  }
}
```

On first tool use, Artie may ask you to sign in, link an environment, and approve scopes. Do not add an API key for a new setup.

Codex and other OAuth clients: see the [MCP documentation](https://www.artie.com/docs/api/mcp).

## Help

| Topic | Route |
| --- | --- |
| Hosted product, OAuth, pipelines | [MCP docs](https://www.artie.com/docs/api/mcp), [Dashboard](https://app.artie.com) |
| Code or protocol bug in this repo | GitHub issue |

## License

MIT. See [LICENSE](LICENSE).
