import { test, expect } from "../../lib/scope-actors";
import { flowAnnotation } from "../../lib/flow-meta";

// Draft until managed browser and one-sided fallibility runs are recorded.
// Requires the lead's dataset.collab.corrections madeReal claim; no gate bypass.
// UI budget: e2e/README.md, one first-paint/action budget per browser step.
const UI_READY = 60_000;
// Wire: model_hub/serializers/manual_dataset.py and contracts.py.
const CREATE = "/model-hub/develops/create-dataset-manually/";
// Wire/envelopes: model_hub/serializers/dataset_collab_corrections.py.
type Correction = {
  id: string;
  dataset_id: string;
  row_id: string;
  column_id: string;
  before: string | null;
  after: string | null;
  current: string | null;
  reason: string;
  status: string;
  applied_version: number | null;
};
type Result = { status: boolean; result: Correction };
type List = {
  status: boolean;
  result: {
    corrections: Correction[];
    can_apply: boolean;
    total: number;
    page: number;
    page_size: number;
    has_more: boolean;
  };
};
// Columns: model_hub/models/row_activity.py (append-only, synchronous PG trigger).
type Activity = {
  id: string;
  action: string;
  actor_id: string;
  column_id: string;
  before_value: string | null;
  after_value: string | null;
};

test(
  "DSX-WALK-COLLAB-04: Save a proposed cell correction with its reason and retain tenant-private version history.",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "DSX-WALK-COLLAB-04",
      area: "dsx-walks",
      userGoal:
        "An owner saves a proposed corrected cell with its reason and a version without exposing it to another tenant.",
      steps: [
        "seed one dataset, cell value and correction with minted reasons in each tenant",
        "open tenant A data tab and save the proposed correction",
        "read the exact saved status and reason and verify cell, version snapshot and activity in Postgres",
        "open tenant B own corrections as a positive control and deny its reads and writes against tenant A",
      ],
      backendChecks: [
        "Postgres stores the exact corrected cell and applied proposal under tenant A organization and workspace",
        "one version records the owner and exact corrected row snapshot",
        "one new cell activity event records the owner and exact before/after values",
        "tenant B can list and decide its own proposal but receives 404 for tenant A list, create and decision; tenant A remains unchanged",
      ],
    }),
  },
  async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
    // 3 browser steps × UI_READY + 60 s seed/readback headroom; PG commits are synchronous.
    test.setTimeout(240_000);
    const a = scopes.ownerA;
    const b = scopes.ownerB;
    expect(a.organizationId).not.toBe(b.organizationId);
    const prefix = `e2e-corrections-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const seeds: {
      dataset: string;
      row: string;
      column: string;
      correction: string;
      before: string;
      after: string;
      reason: string;
    }[] = [];
    for (const [index, actor] of [a, b].entries()) {
      const created = await scopes.send<{
        result: {
          dataset_id: string;
          rows_created: number;
          columns_created: number;
        };
      }>(actor, "POST", CREATE, {
        dataset_name: `${prefix}-${index}`,
        model_type: "GenerativeLLM",
        number_of_rows: 1,
        number_of_columns: 1,
        columns: [{ name: "answer", type: "text", role: "input" }],
      });
      expect(created.status).toBe(200);
      expect(created.body.result).toMatchObject({
        rows_created: 1,
        columns_created: 1,
      });
      const dataset = created.body.result.dataset_id;
      // Table envelope: model_hub dataset table API, also pinned by dataset.rowTab.activity.spec.ts.
      const table = await actor.api.get<{
        result: {
          table: { row_id: string }[];
          column_config: { id: string; name: string }[];
        };
      }>(`/model-hub/develops/${dataset}/get-dataset-table/`);
      expect(table.result.table).toHaveLength(1);
      expect(table.result.column_config.map((column) => column.name)).toEqual([
        "answer",
      ]);
      const row = table.result.table[0].row_id;
      const column = table.result.column_config[0].id;
      const before = `${prefix}-original-${index}`;
      const after = `${prefix}-corrected-${index}`;
      const reason = `${prefix}-verified-reference-${index}`;
      // Existing grid writer body: UpdateCellValueView, also used by dataset.rowTab.activity.spec.ts.
      expect(
        (
          await scopes.send(
            actor,
            "POST",
            `/model-hub/develops/${dataset}/update_cell_value/`,
            { row_id: row, column_id: column, new_value: before },
          )
        ).status,
      ).toBe(200);
      const proposal = await scopes.send<Result>(
        actor,
        "POST",
        `/model-hub/datasets/${dataset}/corrections/`,
        { row_id: row, column_id: column, value: after, reason },
      );
      expect(proposal.status).toBe(201);
      expect(proposal.body.result).toMatchObject({
        dataset_id: dataset,
        row_id: row,
        column_id: column,
        before,
        after,
        current: before,
        reason,
        status: "suggested",
        applied_version: null,
      });
      seeds.push({
        dataset,
        row,
        column,
        correction: proposal.body.result.id,
        before,
        after,
        reason,
      });
      await testInfo.attach(`seeded-tenant-${index}`, {
        contentType: "application/json",
        body: JSON.stringify({
          organizationId: actor.organizationId,
          workspaceId: actor.workspaceId,
          ...seeds[index],
        }),
      });
    }
    const [own, other] = seeds;
    const path = `/model-hub/datasets/${own.dataset}/corrections/`;
    const otherPath = `/model-hub/datasets/${other.dataset}/corrections/`;
    // Tables/columns: models/develop_dataset.py, dataset_collab_corrections.py,
    // dataset_versions.py; snapshot input.values: services/dataset_version_save.py.
    const readCell = () =>
      probe.pg<{
        value: string;
        organization_id: string;
        workspace_id: string;
      }>(
        `SELECT c.value, d.organization_id, d.workspace_id FROM model_hub_cell c
     JOIN model_hub_dataset d ON d.id = c.dataset_id
     WHERE c.row_id = $1 AND c.column_id = $2 AND d.id = $3 AND NOT c.deleted`,
        [own.row, own.column, own.dataset],
      );
    // ORDER BY a bare `id` would bind to the `id::text` output column and sort as text (10 before 9), so order by the table's numeric id.
    const readEvents = () =>
      probe.pg<Activity>(
        `SELECT id::text, action, actor_id, column_id, before_value, after_value
     FROM model_hub_rowactivity WHERE row_id = $1 AND subject = 'cell' ORDER BY model_hub_rowactivity.id`,
        [own.row],
      );
    expect(await readCell()).toEqual([
      {
        value: own.before,
        organization_id: a.organizationId,
        workspace_id: a.workspaceId,
      },
    ]);
    const eventsBefore = await readEvents();
    expect(
      await probe.pg(
        "SELECT id FROM model_hub_dataset_version WHERE dataset_id = $1 AND NOT deleted",
        [own.dataset],
      ),
    ).toEqual([]);
    const context = await scopes.openContext(browser, a);
    const otherContext = await scopes.openContext(browser, b);
    try {
      for (const current of [context, otherContext]) {
        await current.route("**/*", (route) => {
          const url = new URL(route.request().url());
          return ["localhost", "127.0.0.1"].includes(url.hostname) ||
            ["data:", "blob:"].includes(url.protocol)
            ? route.continue()
            : route.abort("blockedbyclient");
        });
      }
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      // Route: DataTabLayout; existing hooks and copy: Review/CorrectionsBlock.jsx, correctionModel.js.
      await test.step(
        "Open the owner correction",
        async () => {
          await page.goto(`/dashboard/develop/${own.dataset}?tab=data`, {
            waitUntil: "domcontentloaded",
          });
          const rows = page
            .getByTestId("corrections-block")
            .getByTestId("correction-row");
          await expect(rows).toHaveCount(1, { timeout: UI_READY });
          await expect(rows.getByText(own.reason, { exact: true })).toHaveText(
            own.reason,
            { timeout: UI_READY },
          );
        },
        { timeout: UI_READY },
      );
      await test.step(
        "Save the correction and read its persisted status",
        async () => {
          const response = page.waitForResponse(
            (r) =>
              new URL(r.url()).pathname === `${path}${own.correction}/` &&
              r.request().method() === "PATCH",
            { timeout: UI_READY },
          );
          await page
            .getByRole("button", { name: "Save 1 correction", exact: true })
            .click();
          const saved = await response;
          expect(saved.status()).toBe(200);
          expect(saved.request().postDataJSON()).toEqual({ status: "applied" });
          const block = page.getByTestId("corrections-block");
          await expect(
            block.getByText("Saved in v1", { exact: true }),
          ).toHaveText("Saved in v1", { timeout: UI_READY });
          await expect(block.getByText(own.reason, { exact: true })).toHaveText(
            own.reason,
            { timeout: UI_READY },
          );
        },
        { timeout: UI_READY },
      );
      const cellAfter = await readCell();
      expect(cellAfter).toEqual([
        {
          value: own.after,
          organization_id: a.organizationId,
          workspace_id: a.workspaceId,
        },
      ]);
      const decision = await probe.pg<{
        status: string;
        before: string;
        after: string;
        reason: string;
        applied_number: number;
        applied_version_id: string;
        decided_by_id: string;
      }>(
        `SELECT status, before, after, reason, applied_number, applied_version_id, decided_by_id
       FROM model_hub_datasetcorrection WHERE id = $1 AND dataset_id = $2`,
        [own.correction, own.dataset],
      );
      expect(decision).toHaveLength(1);
      expect(decision[0]).toEqual({
        status: "applied",
        before: own.before,
        after: own.after,
        reason: own.reason,
        applied_number: 1,
        applied_version_id: expect.any(String),
        decided_by_id: a.userId,
      });
      const versions = await probe.pg<{
        id: string;
        organization_id: string;
        workspace_id: string;
        created_by_id: string;
      }>(
        `SELECT id, organization_id, workspace_id, created_by_id FROM model_hub_dataset_version
       WHERE dataset_id = $1 AND NOT deleted`,
        [own.dataset],
      );
      expect(versions).toEqual([
        {
          id: decision[0].applied_version_id,
          organization_id: a.organizationId,
          workspace_id: a.workspaceId,
          created_by_id: a.userId,
        },
      ]);
      expect(
        await probe.pg<{ value: string }>(
          `SELECT input->'values'->>$3 AS value FROM model_hub_dataset_version_item
       WHERE dataset_version_id = $1 AND legacy_row_id = $2 AND NOT deleted`,
          [decision[0].applied_version_id, own.row, own.column],
        ),
      ).toEqual([{ value: own.after }]);
      const eventsAfter = await readEvents();
      expect(eventsAfter).toHaveLength(eventsBefore.length + 1);
      expect(eventsAfter.slice(0, -1)).toEqual(eventsBefore);
      expect(eventsAfter[eventsAfter.length - 1]).toEqual({
        id: expect.any(String),
        action: "edit",
        actor_id: a.userId,
        column_id: own.column,
        before_value: own.before,
        after_value: own.after,
      });

      const ownB = await scopes.send<List>(b, "GET", otherPath);
      expect(ownB.status).toBe(200);
      expect(ownB.body.result).toMatchObject({
        can_apply: true,
        total: 1,
        has_more: false,
      });
      expect(ownB.body.result.corrections.map((c) => c.reason)).toEqual([
        other.reason,
      ]);
      await test.step(
        "Open the other tenant positive control without the private reason",
        async () => {
          const pageB = await otherContext.newPage();
          pageB.setDefaultTimeout(UI_READY);
          await pageB.goto(`/dashboard/develop/${other.dataset}?tab=data`, {
            waitUntil: "domcontentloaded",
          });
          const block = pageB.getByTestId("corrections-block");
          await expect(block.getByTestId("correction-row")).toHaveCount(1, {
            timeout: UI_READY,
          });
          await expect(
            block.getByText(other.reason, { exact: true }),
          ).toHaveText(other.reason, { timeout: UI_READY });
          await expect(
            pageB.getByText(own.reason, { exact: true }),
          ).toHaveCount(0, { timeout: UI_READY });
        },
        { timeout: UI_READY },
      );
      const decidedB = await scopes.send<Result>(
        b,
        "PATCH",
        `${otherPath}${other.correction}/`,
        { status: "dismissed" },
      );
      expect(decidedB.status).toBe(200);
      expect(decidedB.body.result).toMatchObject({
        id: other.correction,
        status: "dismissed",
        reason: other.reason,
      });
      for (const denied of [
        await scopes.send(b, "GET", path),
        await scopes.send(b, "POST", path, {
          row_id: own.row,
          column_id: own.column,
          value: other.after,
          reason: other.reason,
        }),
        await scopes.send(b, "PATCH", `${path}${own.correction}/`, {
          status: "dismissed",
        }),
        await scopes.send(b, "PATCH", `${otherPath}${own.correction}/`, {
          status: "applied",
        }),
      ]) {
        expect(denied.status).toBe(404);
        expect(JSON.stringify(denied.body)).not.toContain(own.reason);
        expect(JSON.stringify(denied.body)).not.toContain(own.after);
      }
      const reread = await a.api.get<List>(path);
      expect(reread.result.corrections).toHaveLength(1);
      expect(reread.result.corrections[0]).toMatchObject({
        id: own.correction,
        status: "applied",
        reason: own.reason,
        current: own.after,
        applied_version: 1,
      });
      expect(await readCell()).toEqual(cellAfter);
      expect(await readEvents()).toEqual(eventsAfter);
    } finally {
      await context.close();
      await otherContext.close();
    }
  },
);
