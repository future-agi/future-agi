# EE projection of API-key apps (`ee-apps-v2.json`)

This is the contract for the EE consumer. `emit/ee-apps.json` and `emit/ee-settings.json` are unchanged: EE's reader refuses members it does not know, so the key information lives in a separate file, `emit/ee-apps-v2.json` (schema `connector-ee-apps/v2`).

## What the file holds

`{ schema, version, sha256, apps: [...] }`. Each app is today's `IntegrationAppDefinition` (`id`, `name`, `description`, `category`, `group`, `oauth`, `mcpUrl`, `envPrefix`, `source`) plus an optional `apiKey`.

- An app with an EE-usable OAuth provider has exactly its v1 definition (same bytes for each member). Only a built-in app (the ids EE ships: gmail, google-calendar, google-drive, slack, github, linear, notion, atlassian) also gets `apiKey`, when it has a key provider.
- An app that EE can reach only through a key has an **empty `oauth` (`{}`)**, its fixed vendor `mcpUrl`, and `apiKey`. `envPrefix` is still unique, and built-in ids and prefixes are kept.
- `apiKey` is emitted only for a vendor MCP provider over http at a **fixed** URL, whose parts all go in a header or the query and include at least one secret part. Apps whose URL or credential needs a per-connection value (`{tenant}` hosts, URL-variable parts, host selectors) and rest providers are not in `apiKey`.
- There is no 64-app cap on this file. The cap is EE's limit on the v1 settings file, which this is not.

## `apiKey`

```json
"apiKey": { "parts": [ { "in": "header", "name": "Authorization", "prefix": "Bearer ", "secret": true,
  "label": "Service account API key", "help": "...", "helpUrl": "https://..." } ] }
```

Each part (1 to 8):

| member | meaning |
| --- | --- |
| `in` | `header` or `query`: where EE sends it. |
| `name` | the header or query parameter name (an HTTP token). |
| `prefix` | text EE puts before the value, e.g. `Bearer `. |
| `value` | a constant, non-secret part EE sends as given. Never present on a secret part. |
| `scheme`, `basicPassword` | `scheme: basic` means send `Authorization: Basic base64(<value>:<basicPassword>)`, with the literal `basicPassword`. |
| `secret` | whether the user enters it and EE masks it. |
| `label` | field label, 60 characters at most. |
| `help`, `helpUrl` | optional text (300 characters at most) and an https page that says where to get the key. |

A part with no `value` is entered by the end user. The file is checked at emit time (`CheckEEAppsV2File`): header-name shape, text without spaces at either end, an https `helpUrl`, no `value` on a secret part, and at least one secret part.

## Example: Atlassian (Jira and Confluence)

```json
{ "id": "atlassian", "name": "Jira and Confluence", "category": "developer", "group": "other",
  "oauth": {}, "mcpUrl": "https://mcp.atlassian.com/v2/mcp?tools=all", "envPrefix": "OMEGA_INTEGRATION_ATLASSIAN",
  "apiKey": { "parts": [ { "in": "header", "name": "Authorization", "prefix": "Bearer ", "secret": true,
    "label": "Service account API key", "help": "...", "helpUrl": "https://developer.atlassian.com/..." } ] },
  "source": "built-in" }
```

Atlassian's OAuth provider (`rovo-mcp`) needs a client only the owner registers and is not EE-projected, so its `oauth` is empty. For an app with both (github, linear), `oauth` is its v1 OAuth and `apiKey` sits beside it, so EE can offer "Sign in" when the operator has set the client and "Use a key" always.

## Where the key lives

The key is entered by the end user and stored in EE's own vault. The FA catalog never holds a value: a secret part has no `value`, and no `default` exists.

## What EE must render

For each part with `secret` true (or no `value`): a text field with `label`, the `help` text and a link to `helpUrl`; masked when `secret`. On connect, EE sends each part to `mcpUrl` as `in`/`name` says: header `name: prefix + entered value`, or query `name=prefix + entered value`.
