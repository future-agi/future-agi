# Gateway > MCP > Registry screenshots

The Registry tab at `/dashboard/gateway/mcp?tab=registry`, light theme, at desktop
(1440x900) and phone (390x844) widths. Each shot shows the viewport only.

| File | Width | Role | State |
|---|---|---|---|
| `registry-owner-list-1440.png` | 1440 | Owner | List: org entry approved, org entry pending review, official-registry entry approved |
| `registry-owner-list-390.png` | 390 | Owner | Same list as cards |
| `registry-owner-dialog-1440.png` | 1440 | Owner | "Add registry entry" dialog opened from "Add entry" |
| `registry-owner-dialog-390.png` | 390 | Owner | Same dialog |
| `registry-member-list-1440.png` | 1440 | Member | Read-only list: only approved entries, "Add entry" disabled, "Owner or Admin only" |
| `registry-member-list-390.png` | 390 | Member | Same, as cards |
| `registry-owner-empty-1440.png` | 1440 | Owner | Empty state: "No registry entries yet" with "Add entry" |
| `registry-owner-empty-390.png` | 390 | Owner | Same empty state |

## How they were produced

- Real stack, no mocked responses. The Django backend ran with `manage.py runserver`
  on a local Postgres database that had every migration applied. The Vite dev server
  pointed at it. Every registry request in the shots is a real
  `GET /agentcc/mcp-registry/?page=1&limit=200` that returned 200.
- Seeded with `manage.py shell`: one organization ("Acme Labs") with an Owner and a
  Member. The rows were `io.acme/documents` 1.2.0 (org, approved, Streamable HTTP),
  `io.acme/tickets` 0.3.1 (org, pending, SSE) and
  `io.github.modelcontextprotocol/filesystem` 2025.7.1 (official registry, approved).
  The empty-state shots were taken before any rows existed.
- Each role signed in through the app's own login page (`/auth/jwt/login`). Headless
  Chromium (Playwright 1.57) then opened the Registry tab at each width. The dialog
  shots click "Add entry".
- The red "Gateway unreachable" banner at the top of every shot belongs to the MCP
  page. It shows because the Go gateway was not running locally, and it does not
  affect the Registry tab.
- At both widths the page has no horizontal overflow: the document scroll width
  matched the viewport width, and no element extended past the right edge.
