# The MCP tool catalog

What a coding agent sees at `/mcp`, and what Falcon can call.

| File | Says |
| --- | --- |
| `surface.yaml` | Which tools are listed by default (`core`), and which are offered nowhere (`hidden`). |
| `tools.yaml` | What each tool is wired to: API operation, group, read or write, page limits. |
| `guide/*.yaml` | What a model reads: title, description, search words, one line per input. |
| `tools.generated.json` | Built from the three above and the API contract. Never edit it. |

After any change: `python scripts/generate-mcp-tools.py` from the repository root.

## Adding a tool

1. Add the entry to `tools.yaml` and raise `expected_tool_count`.
2. Add its words to `guide/<area>.yaml`. The API contract rarely explains an input, so an entry without words is a tool that agents fill in wrongly.
3. Leave it out of `core`. It is found with `search_tools` from the first day.
4. If its view answers 404 while a server setting is off, name the setting: `requires_settings: [HARNESS_VERSIONING_ENABLED]`. The tool is then listed, found and callable only while the setting is on, over MCP and in the app.
5. If the contract calls an input a bare object although its view checks the fields, name the definition: `body_schemas: {query_config: DashboardQuery}`. The fields are then in the schema, without prose; any other object is still accepted.

A tool moves to `core` when many people ask for its job, and something else leaves. Every tool there costs every user of every coding agent tokens on each request, and more choices make the right one harder.

## Words that work

- The first sentence says what the tool does and what comes back, in the words a person would type.
- Then: when to use it and not its neighbour, where the IDs come from, what it costs or destroys.
- Every input: meaning, format, and one exact example that the view accepts, if the format is not obvious.
- `drop` inputs that only the web app needs. `omit` answer fields that only a screen needs.
- `whole_text: true` for a tool that opens one text to be read or edited. Elsewhere long texts are shortened.
- `no_default: [cursor_mode]` takes the default of an input out of the schema, where a model that repeats it would change what the call does.

`mcp_server/tests/test_public_surface.py` checks the size of the default list, that every listed input is explained, and that descriptions fit what clients keep.
