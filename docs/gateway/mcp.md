# AI Gateway MCP

The AI Gateway exposes configured upstream MCP servers over `/mcp`.

- `tools/list` returns the tools of your organization's servers, each named
  `<server>__<tool>` using the gateway's configured namespace separator
  (default `__`). For example, for a server with id `github`, its
  `search_issues` tool is `github__search_issues`.

## Tool names: gateway vs local CLI

MCP tool names use different separators depending on where the server is
registered:

| Context | Format | Example (`cfdocs`) |
| --- | --- | --- |
| AI Gateway (`/mcp`, `tools/list`) | `<server>__<tool>` (double underscore, default separator) | `cfdocs__search_cloudflare_documentation` |
| Omega CLI (`omega mcp add`, local `omega run --spec`) | `<server>_<tool>` (single underscore) | `cfdocs_search_cloudflare_documentation` |

Use the **double-underscore** name (`cfdocs__search_cloudflare_documentation`)
when calling through the AI Gateway `/mcp` endpoint or configuring gateway
allowlists/blocklists. Use the **single-underscore** name
(`cfdocs_search_cloudflare_documentation`) in a local Omega CLI agent spec
(`omega run --spec agent.json`) when the server is added directly with
`omega mcp add`. Copying the gateway form into a local spec produces
`No tool is registered for cfdocs__search_cloudflare_documentation`.
