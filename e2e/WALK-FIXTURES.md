# Walk fixtures for screens the stock stack cannot reach

Some walk rows ask for a screen that the default e2e stack (`bin/e2e up`, gateway
profile `stock`) does not show. This file says, per row, why, and what turns the
screen on without changing a product setting and without any secret. If no
fixture can reach a screen, it says so and names the test that covers it.

Rows are the OME-146 r2 walk rows (`docs/qa/ome146-r2/walk.md` on the walk
branch). Frontend paths below are under `frontend/src/`.

## Row 36: Connectors detail / connect screen (stack profile)

**Why the stock walk sees only "Connectors aren't turned on".** The Connectors
page (`/dashboard/gateway/integrations`,
`sections/gateway/connectors/IntegrationsSection.jsx`) reads the console's MCP
status, `GET /agentcc/gateways/default/mcp-status/` (`useMCPStatus` in
`sections/gateway/mcp/hooks/useMCPConfig.js`, which reads through
`readMCPStatus.js`; endpoint `endpoints.gateway.mcpStatus` in
`utils/axios.js`). It shows the off state (`sections/gateway/mcp/MCPOffState.jsx`,
`CONNECTORS_OFF_TITLE` "Connectors aren't turned on") when:

- the status says `enabled !== true` with `reason: "gateway_mcp_disabled"`
  (`isMCPTurnedOff`, `sections/gateway/mcp/utils.js`): the whole page is the off
  state (what the walk saw), or
- MCP is otherwise off at runtime (`isMCPRuntimeOff`,
  `sections/gateway/mcp/hooks/mcpRuntimeState.js`, through `releaseShown` in
  `useMCPReleaseFeatures.js`): the page body is the off state.

A status whose `features.catalog` is `false` shows "Not available in this
deployment" instead (`releaseSwitchesOff`), not the off state.

The status reflects the gateway the stack runs. The `stock` gateway config
(`e2e/stack/gateway.e2e.yaml`, profile `stock` in
`e2e/stack/gateway-profiles.json`) runs with MCP off on purpose, so stock keeps
its MCP-off coverage (`flows/gateway/connectors/browse.spec.ts` checks the off
state there). Nothing in the frontend is wrong; there is no frontend flag to
flip.

**Fixture: the existing `mcp` gateway profile** (`e2e/stack/gateway-profiles.json`
`mcp`; see "The MCP-on profile" in `e2e/README.md`). It runs the same product
with a gateway config that serves MCP (`e2e/stack/gateway.mcp.yaml`), the
overlay `e2e/stack/docker-compose.mcp-e2e.yml` with the `mcp-mock` service, and
a one-app fixture catalogue whose only app is **E2E Echo** (`e2e-echo`, an
API-key app whose URL is fixed to the isolated mock; `MCP_MOCK` in
`e2e/lib/public-network.ts`). No product setting changes; the overlay's MCP
state key is a fixed, published test value, and the mock generates its own
short-lived TLS certificate. Nothing contacts a real vendor.

On the cloud test VM (not a laptop):

```bash
export E2E_STACK=standalone E2E_GATEWAY_PROFILE=mcp DOCKER_CONTEXT=default
bin/e2e build standalone
bin/e2e build mcpmock
bin/e2e up
```

Walk steps (1440 and 390):

1. Sign in as an org **Owner or Admin** (Connect is Owner/Admin only,
   `sections/gateway/hooks/useGatewayAdmin.js`; any member can browse and open
   the detail).
2. Open `/dashboard/gateway/integrations`. The grid lists **E2E Echo**.
3. Click its row (AG Grid row id `e2e-echo`), or open
   `/dashboard/gateway/integrations?app=e2e-echo` directly (the `app` search
   parameter, `APP_PARAM` in `IntegrationsSection.jsx`). The detail drawer
   opens as a dialog named "E2E Echo", with the API key field and **Connect**
   (or **Connect and turn on MCP**, under "Adding this connector turns MCP on
   for the organization.", while the org's saved MCP setting is off). That is
   the detail/connect screen for row 36.
4. To see a connected app, type the mock's key (`MCP_MOCK.bearer` in
   `e2e/lib/public-network.ts`, a fixed test value) and press Connect; the add
   calls only the isolated mock. Shooting the drawer without connecting is
   enough for the layout check.

The automated equivalent is GW-E2E-022:
`bin/e2e test flows/gateway/connectors/browse.spec.ts` on that profile.

To browse the catalogue this build ships instead (many apps, nothing added, no
mock): `E2E_GATEWAY_PROFILE=mcp-catalog`, `bin/e2e build standalone`,
`bin/e2e up`, then `bin/e2e test flows/gateway/connectors/browse-real-catalog.spec.ts`
(GW-E2E-033). Its apps open the same detail drawer; adding one would call the
vendor, so on that profile stop at the drawer.

## Row 37c: Execute code drawer (product decision, not reachable by design)

Custom Python code is turned off in the product:

- `sections/develop-detail/AddColumn/common.js`:
  `EXECUTE_CODE_COLUMN_OFFERED = false` ("Execute Custom Code stays out of the
  Add column menu (and the Conditional Node branches) until its backend test is
  green"). So Add column > search "code" shows "No columns found".
- On an existing code column (`originType === "python_code"`, `isCodeColumn` in
  `AddColumn/ExecuteCode/codeDisabled.js`), the column menu's **Configure
  Dynamic Column** is shown **disabled** with `CODE_COLUMNS_DISABLED_REASON` as
  its tooltip ("Custom Python code is turned off. Existing values stay
  readable, but code cannot be tested, added, edited or re-run.") and opens
  nothing (`sections/develop-detail/DataTab/common.js` `columnActionMenuItems`).
- The server refuses every code preview, create, edit and re-run.

The only opener of the Execute code drawer is the Add column choice
(`AddColumn/AddColumnDrawer.jsx`, `executeCustomCode` ->
`setOpenExecuteCode(true)`), which is not offered. So no fixture can open that
drawer without turning the product decision around; this fix does not flip it.
The drawer's phone layer is covered by
`sections/develop-detail/AddColumn/__tests__/ExecuteCode.phone-layer.test.jsx`;
the gate by `r566-code-disabled.test.jsx`, `code-door-followups.test.jsx`,
`execute-code-offered.test.js` and `l5-g4-execute-code-absent.test.js` (same
folder).

**Fixture: a seeded code column**, so a walk can check the surface that IS
shown, the disabled door. The product cannot create a code column, so the seed
is one direct write: `e2e/lib/code-column-fixture.ts` `seedCodeColumn` changes
one plain column's `source` from `OTHERS` to `python_code`, only on a dataset of
the test org whose name starts with `e2e-` (offline checks:
`e2e/harness/code-column-fixture.spec.ts`). No setting is read or changed.

The SQL follows the backend models: `Column` and `Dataset` in
`futureagi/model_hub/models/develop_dataset.py` (no `db_table`, so
`model_hub_column` / `model_hub_dataset`; `Column.dataset`,
`Dataset.organization`, `Dataset.name`), `deleted` from
`futureagi/tfc/utils/base_model.py` `BaseModel`, and the source values
`SourceChoices.OTHERS = "OTHERS"` / `PYTHON_CODE = "python_code"` in
`futureagi/model_hub/models/choices.py`. A dataset made with
`create-dataset-manually` gets `OTHERS` columns
(`model_hub/views/datasets/create/blank_grid.py`), and the dataset page reads a
column's origin type from `source`.

In a walk or flow with the `actor` and `probe` fixtures (`e2e/lib/fixtures.ts`;
`flows/journeys/two-tenant-isolation.spec.ts` seeds the same way with
`e2e/lib/legacy-cell-fixture.ts`):

```ts
import { seedCodeColumn } from "../../lib/code-column-fixture";

const datasetName = `e2e-ome146-37c-${Date.now().toString(36)}`;
const created = await actor.api.post<{ result: { dataset_id: string } }>(
  "/model-hub/develops/create-dataset-manually/",
  { dataset_name: datasetName, number_of_rows: 2, number_of_columns: 1 },
);
const datasetId = created.result.dataset_id;
const [column] = await probe.pg<{ id: string }>(
  `SELECT col.id::text AS id FROM model_hub_column col
   JOIN model_hub_dataset d ON d.id = col.dataset_id
   WHERE d.id = $1 AND d.organization_id = $2 AND NOT col.deleted`,
  [datasetId, actor.organizationId],
);
await seedCodeColumn((text, values) => probe.pg(text, values), {
  columnId: column.id,
  datasetId,
  organizationId: actor.organizationId,
  datasetName,
});
```

Walk steps (1440 and 390):

1. Open `/dashboard/develop/<datasetId>` (Data tab).
2. Open the header menu of the seeded column ("Column 1").
3. Shoot **Configure Dynamic Column** shown disabled, then hover it and shoot
   its tooltip (the reason above).
4. Optionally, Add column > search "code": "No columns found".

## Row 37e: Run annotations drawer (no entry point in the product)

The dataset "Run annotations" drawer
(`sections/develop-detail/Annotations/RunAnnotations.jsx`) is rendered only by
`sections/develop-detail/AnnotationsTab/AnnotationsTab.jsx`, and nothing
imports `AnnotationsTab` (the router mounts only `AnnotationsTab/PreviewScreen`,
`routes/sections/dashboard.jsx`). The dataset page has no annotations tab
(`DevelopDetailView.jsx` `TabOptions`: Data, Experiments, Summary,
Optimization). The two other openers of the drawer's store
(`useRunAnnotationsStore`) are also dead ends:

- `DevelopBarRightSection/DevelopAnnotationRightSection.jsx` ("Create New View")
  is imported by nothing.
- The Summary > Human review empty state ("No annotation labels added",
  `DatasetSummaryTab/AnnotationCard.jsx` > `EmptyCard.jsx`) shows its "Add
  annotation" button only when no `datasetId` is passed, and `HumanReviewTab`
  always passes one (`DatasetSummaryTab.jsx` gives it `datasetId || dataset`),
  so no button shows (what the walk saw). Its action would switch to the
  missing "annotations" tab anyway.

The product's way to annotate dataset rows is annotation queues: select rows on
the Data tab > **Add to queue** (`DevelopBarRightSection/DevelopDataSelectionActive.jsx`,
which opens `sections/annotations/queues/components/add-to-queue-dialog.jsx`,
a popover anchored to the button), or the row drawer's "Add to annotation
queue…" (`DataTab/DatapointDrawerV2/RowMoreMenu.jsx`), and Human review's
**Open queue** / **Review N pending** once a queue exists
(`DatasetSummaryTab/HumanReviewTab.jsx`). So the drawer is a retired surface,
not a stack setting: no seed or profile can open it, and wiring it back in
would revive the legacy per-dataset annotation views whose list the page no
longer shows. Its phone layer is covered by
`sections/develop-detail/Annotations/__tests__/RunAnnotations.phone-layer.test.jsx`.

Walk steps for row 37e, re-scoped to the live path (1440 and 390): open any
dataset with rows (`/dashboard/develop/<datasetId>`), select one or more rows
on the Data tab, press **Add to queue**, and shoot the queue picker that opens.
