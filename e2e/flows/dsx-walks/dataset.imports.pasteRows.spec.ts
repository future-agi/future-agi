import type { Page, Request } from "@playwright/test";
import { test, expect, type ScopeActor } from "../../lib/scope-actors";
import { POLL } from "../../lib/state-probe";
import { flowAnnotation } from "../../lib/flow-meta";

// Draft: source-pinned only; managed execution and per-check fallibility are owed.
// e2e/README.md, Writing a flow: browser first-paint budget.
const UI_READY = 60_000;
// model_hub/serializers/manual_dataset.py and model_hub/urls.py: manual creation.
const CREATE = "/model-hub/develops/create-dataset-manually/";
// DevelopDataRightSection.jsx and PasteRowsDialog.jsx: served persistence paths.
const tablePath = (id: string) =>
  `/model-hub/develops/${id}/get-dataset-table/`;
const columnPath = (id: string) =>
  `/model-hub/develops/${id}/add_static_column/`;
const rowsPath = (id: string) => `/model-hub/develops/${id}/add_rows/`;
// Versions/SaveVersionDialog.jsx: staged rows are saved as one versions POST.
const versionsPath = (id: string) => `/model-hub/datasets/${id}/versions/`;
// DatasetListCells.jsx: ordinary landing list and dataset link destination.
const LANDING = "/dashboard/develop";
// develop_dataset.py:GetDatasetTableView offset pagination, used by the grid.
const PAGE = { current_page_index: 0, page_size: 25 };

// develop_dataset.py:GetDatasetTableView, format_table_row and format_table_column.
type TableColumn = { id: string; name: string; data_type: string };
type Table = {
  result: {
    column_config: TableColumn[];
    table: ({ row_id: string; order: number } & Record<string, unknown>)[];
  };
};
type SheetRow = { question: string; sku: string };
type Dataset = { id: string; name: string; actor: ScopeActor; marker: string };
// model_hub/models/develop_dataset.py: Dataset, Column, Row and Cell;
// tfc/utils/base_model.py: inherited deleted flag and default Django table names.
type Stored = {
  dataset: {
    id: string;
    name: string;
    organization_id: string;
    workspace_id: string;
    deleted: boolean;
  };
  columns: { id: string; name: string; data_type: string; deleted: boolean }[];
  rows: { id: string; order: number; deleted: boolean }[];
  cells: {
    id: string;
    row_id: string;
    column_id: string;
    value: string;
    deleted: boolean;
  }[];
};
// Read complete records, including tombstones, to catch writes hidden by list filtering.
// Relationships and order are pinned to the four models above; all scope values bind.
const SNAPSHOT = `
  SELECT jsonb_build_object(
    'dataset', to_jsonb(d),
    'columns', COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id)
      FROM model_hub_column c WHERE c.dataset_id = d.id), '[]'::jsonb),
    'rows', COALESCE((SELECT jsonb_agg(to_jsonb(r) ORDER BY r."order", r.id)
      FROM model_hub_row r WHERE r.dataset_id = d.id), '[]'::jsonb),
    'cells', COALESCE((SELECT jsonb_agg(to_jsonb(v) ORDER BY v.row_id, v.column_id, v.id)
      FROM model_hub_cell v WHERE v.dataset_id = d.id), '[]'::jsonb)
  ) AS snapshot
  FROM model_hub_dataset d
  WHERE d.id = $1 AND d.organization_id = $2 AND d.workspace_id = $3
`;

// GetDatasetTableView returns cells keyed by column UUID, not column name.
// `columns` is the exact column list the table must hold; `pick` the ones read
// (the pre-create table only has `question`).
type SheetColumn = keyof SheetRow;
const SHEET_COLUMNS: SheetColumn[] = ["question", "sku"];
function values(
  table: Table["result"],
  columns: SheetColumn[] = SHEET_COLUMNS,
  pick: SheetColumn[] = columns,
): Partial<SheetRow>[] {
  expect(table.column_config.map((column) => column.name)).toEqual(columns);
  const ids = new Map(table.column_config.map((column) => [column.name, column.id]));
  return table.table.map((row) =>
    Object.fromEntries(
      pick.map((name) => [
        name,
        (row[ids.get(name)!] as { cell_value: string }).cell_value,
      ]),
    ),
  );
}

// DatasetRowCellRequestSerializer and PasteRowsDialog.jsx: name-based row batches.
function rowBody(rows: SheetRow[]) {
  return {
    rows: rows.map((row) => ({
      cells: [
        { column_name: "question", value: row.question },
        { column_name: "sku", value: row.sku },
      ],
    })),
  };
}

test(
  "DSX-WALK-IN-11: Paste complete rows with exact values and intentional omissions within the owning workspace",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "DSX-WALK-IN-11",
      area: "dsx-walks",
      userGoal:
        "Paste complete rows into an existing dataset without changing malformed input into partial writes, losing quoted values or intentional Skip choices, or exposing another tenant’s data.",
      steps: [
        "Open each owned dataset from the ordinary landing list, without launch overrides.",
        "Refuse malformed CSV, ragged rows, mixed-validity JSON collections and partial-invalid JSONL without any mutation.",
        "Preview quoted CSV, reselect Create column and Skip, then submit only the intended values.",
        "Reload the grid and append TSV, JSON arrays, rows wrappers and JSONL through Paste.",
        "Reload exact values and refuse foreign-organization and wrong-workspace reads and writes with owner positive controls.",
      ],
      backendChecks: [
        "Malformed pasted CSV and JSON produce no column or row requests and leave both API and Postgres dataset snapshots unchanged.",
        "Valid CSV, TSV, JSON and JSONL persist exact ordered cell values, quoted separators/newlines/escaped quotes and leading-zero strings in the owning dataset.",
        "Intentional Skip survives reselection and omits the discarded column and values from the submitted batch, table API and Postgres.",
        "Foreign-organization and wrong-workspace table reads and mutations return 404 without disclosure or dataset changes, while each owner can read and write its own exact values.",
      ],
    }),
  },
  async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
    test.setTimeout(1_500_000);
    // 16 short stages * 60 s + 2 final stages * (180 s CDC + 60 s UI) + 60 s headroom.
    const ui = expect.configure({ timeout: UI_READY });
    const prefix = `e2e-paste-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    expect(scopes.ownerA.organizationId).not.toBe(scopes.ownerB.organizationId);
    expect(scopes.ownerA.workspaceId).not.toBe(scopes.emptyWorkspace.id);
    const datasets: Dataset[] = [];
    const completed = new Map<string, { api: Table["result"]; pg: Stored }>();

    for (const [label, actor] of [
      ["a", scopes.ownerA],
      ["b", scopes.ownerB],
    ] as const) {
      const name = `${prefix}-${label}`;
      // ManualDatasetSchemaRequestSerializer: zero rows requires a named schema.
      const created = await scopes.send<{
        result: {
          dataset_id: string;
          rows_created: number;
          columns_created: number;
        };
      }>(actor, "POST", CREATE, {
        dataset_name: name,
        number_of_rows: 0,
        number_of_columns: 1,
        columns: [{ name: "question", type: "text", role: "input" }],
      });
      expect(created.status).toBe(200);
      expect(created.body.result).toMatchObject({
        rows_created: 0,
        columns_created: 1,
      });
      const dataset = {
        id: created.body.result.dataset_id,
        name,
        actor,
        marker: name,
      };
      datasets.push(dataset);
      await testInfo.attach(`seeded-${label}`, {
        contentType: "application/json",
        body: JSON.stringify({
          datasetId: dataset.id,
          name,
          organizationId: actor.organizationId,
          workspaceId: actor.workspaceId,
        }),
      });
    }

    const read = async (dataset: Dataset) => {
      const response = await scopes.send<Table>(
        dataset.actor,
        "GET",
        tablePath(dataset.id),
        undefined,
        PAGE,
      );
      expect(response.status).toBe(200);
      return response.body.result;
    };
    const stored = async (dataset: Dataset) => {
      const result = await probe.pg<{ snapshot: Stored }>(SNAPSHOT, [
        dataset.id,
        dataset.actor.organizationId,
        dataset.actor.workspaceId,
      ]);
      expect(result).toHaveLength(1);
      return result[0].snapshot;
    };
    const snapshot = async (dataset: Dataset) => ({
      api: await read(dataset),
      pg: await stored(dataset),
    });

    for (const own of datasets) {
      const foreign = datasets.find((dataset) => dataset.id !== own.id)!;
      const context = await scopes.openContext(browser, own.actor, {
        options: { viewport: { width: 1440, height: 1000 } },
        // ScopeActors already requires localhost endpoints. No external page traffic.
        guard: async (ctx) => {
          await ctx.route(
            (url) =>
              ["http:", "https:"].includes(url.protocol) &&
              url.hostname !== "localhost",
            (route) => route.abort("blockedbyclient"),
          );
        },
      });
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      page.setDefaultNavigationTimeout(UI_READY);
      const writes: { path: string; body: unknown }[] = [];
      const record = (request: Request) => {
        const path = new URL(request.url()).pathname;
        if (
          request.method() === "POST" &&
          [columnPath(own.id), rowsPath(own.id), versionsPath(own.id)].includes(
            path,
          )
        ) {
          writes.push({ path, body: request.postDataJSON() });
        }
      };
      page.on("request", record);
      // PasteRowsDialog.jsx: title also includes its format description.
      const dialog = page.getByRole("dialog", { name: /^Paste rows/ });
      const input = dialog.getByRole("textbox", {
        name: "Pasted rows",
        exact: true,
      });
      const add = dialog.getByTestId("paste-rows-add");
      const expected: SheetRow[] = [];
      const discarded = `${own.marker}-discarded`;
      const csvRows = [
        { question: `${own.marker}, first\nsaid "yes"`, sku: "00123" },
        { question: `${own.marker}-second`, sku: "00456" },
      ];
      const csv = `question,sku,discard\n"${own.marker}, first\nsaid ""yes""",00123,${discarded}\n${own.marker}-second,00456,${discarded}-again`;
      const openPaste = async () => {
        // DevelopDataRightSection.jsx; importOptions.js + DatasetOptions.jsx.
        await page
          .getByRole("button", { name: "Add rows", exact: true })
          .click();
        await page
          .getByRole("button")
          .filter({ has: page.getByText("Paste", { exact: true }) })
          .click();
        await ui(dialog).toBeVisible();
      };
      const preview = async (headers: string[], rows: string[][]) => {
        const table = dialog.getByTestId("paste-rows-preview");
        await ui(table.locator("thead th")).toHaveText(headers);
        await ui(table.locator("tbody tr")).toHaveCount(rows.length);
        for (const [index, cells] of rows.entries()) {
          const row = table.locator("tbody tr").nth(index);
          await ui(row.locator("td")).toHaveText(cells);
          for (const [column, value] of cells.entries()) {
            // Raw title preserves tabs/newlines that text matchers normalize.
            await ui(row.locator("td").nth(column)).toHaveAttribute(
              "title",
              value,
            );
          }
        }
      };
      // Versions/SaveVersionDialog.jsx: the base is the latest version (none before the first save).
      let baseVersionId: string | null = null;
      const persist = async (rows: SheetRow[], createsColumn: boolean) => {
        const before = writes.length;
        const beforeTable = await read(own);
        const columnResponse = createsColumn
          ? page.waitForResponse(
              (r) =>
                new URL(r.url()).pathname === columnPath(own.id) &&
                r.request().method() === "POST",
              { timeout: UI_READY },
            )
          : undefined;
        await ui(add).toBeEnabled();
        await add.click();
        if (columnResponse) {
          // PasteRowsDialog.jsx add(): a new column is created at once, even when rows are staged.
          const column = await columnResponse;
          expect(column.status()).toBe(200);
          expect(await column.json()).toMatchObject({
            result: "Column added successfully",
          });
        }
        await ui(dialog).toBeHidden();
        // PasteRowsDialog.jsx add(): with gridWrites "versioned" (realBackendCaps.js datasetCaps)
        // the rows become pending add_row ops; add_rows is not called and nothing is saved yet.
        await ui(
          page.getByText(
            new RegExp(
              `^${rows.length} pasted ${rows.length === 1 ? "row" : "rows"} added to pending changes`,
            ),
          ),
        ).toBeVisible();
        const unsaved = page.getByRole("status", {
          name: "Unsaved changes",
          exact: true,
        });
        await ui(unsaved.getByTestId("pending-save")).toBeVisible();
        // A created column is added at once, so only `question` can be compared with the table before it.
        const existing: SheetColumn[] = createsColumn ? ["question"] : SHEET_COLUMNS;
        expect(values(await read(own), SHEET_COLUMNS, existing)).toEqual(
          values(beforeTable, existing),
        );
        const ids = new Map(
          (await read(own)).column_config.map((column) => [column.name, column.id]),
        );
        await unsaved
          .getByRole("button", { name: "Review & save version", exact: true })
          .click();
        await ui(page.getByTestId("save-version-submit")).toBeEnabled();
        const response = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === versionsPath(own.id) &&
            r.request().method() === "POST",
          { timeout: UI_READY },
        );
        await page.getByTestId("save-version-submit").click();
        const saved = await response;
        expect(saved.status()).toBe(201);
        const operations = rows.map((row) => ({
          op: "add_row",
          temp_id: expect.stringMatching(/^new-/),
          cells: { [ids.get("question")!]: row.question, [ids.get("sku")!]: row.sku },
          split_ids: [],
          metadata: {},
          source: { type: "paste", label: "Pasted" },
        }));
        const body = {
          base_version_id: baseVersionId,
          description: expect.any(String),
          operations,
        };
        expect(saved.request().postDataJSON()).toEqual(body);
        const result = (
          (await saved.json()) as {
            status: boolean;
            result: { version: { id: string }; row_id_map: Record<string, string> };
          }
        ).result;
        expect(Object.keys(result.row_id_map)).toHaveLength(rows.length);
        baseVersionId = result.version.id;
        await ui(unsaved).toHaveCount(0);
        expect(writes.slice(before)).toEqual([
          ...(createsColumn
            ? [
                {
                  path: columnPath(own.id),
                  body: { new_column_name: "sku", column_type: "text" },
                },
              ]
            : []),
          { path: versionsPath(own.id), body },
        ]);
        expected.push(...rows);
      };
      const assertPersistence = async () => {
        const api = await read(own);
        expect(values(api)).toEqual(expected);
        expect(api.table.map((row) => row.order)).toEqual(
          expected.map((_, index) => index),
        );
        expect(api.column_config.map((column) => column.data_type)).toEqual([
          "text",
          "text",
        ]);
        expect(new Set(api.table.map((row) => row.row_id)).size).toBe(
          expected.length,
        );
        const pg = await stored(own);
        expect(pg.dataset).toMatchObject({
          id: own.id,
          name: own.name,
          organization_id: own.actor.organizationId,
          workspace_id: own.actor.workspaceId,
          deleted: false,
        });
        expect(
          pg.columns
            .map((column) => ({
              id: column.id,
              name: column.name,
              data_type: column.data_type,
              deleted: column.deleted,
            }))
            .sort((a, b) => a.name.localeCompare(b.name)),
        ).toEqual(
          api.column_config
            .map((column) => ({ ...column, deleted: false }))
            .map(({ id, name, data_type, deleted }) => ({
              id,
              name,
              data_type,
              deleted,
            }))
            .sort((a, b) => a.name.localeCompare(b.name)),
        );
        expect(
          pg.rows.map((row) => ({
            id: row.id,
            order: row.order,
            deleted: row.deleted,
          })),
        ).toEqual(
          api.table.map((row, order) => ({
            id: row.row_id,
            order,
            deleted: false,
          })),
        );
        expect(pg.cells).toHaveLength(expected.length * 2);
        for (const [index, row] of api.table.entries()) {
          for (const column of api.column_config) {
            const cells = pg.cells.filter(
              (cell) =>
                cell.row_id === row.row_id && cell.column_id === column.id,
            );
            expect(cells).toHaveLength(1);
            expect(cells[0]).toMatchObject({
              value: expected[index][column.name as keyof SheetRow],
              deleted: false,
            });
          }
        }
        expect(JSON.stringify({ api, pg })).not.toContain(discarded);
        return { api, pg };
      };
      const assertGrid = async (api: Table["result"], target: Page = page) => {
        // DevelopDataV2.jsx AG Grid uses column UUIDs; DatasetHeaderBar names the dataset.
        await ui(
          target.getByLabel(`Dataset ${own.name}. Click to copy the name.`, {
            exact: true,
          }),
        ).toBeVisible();
        for (const column of api.column_config) {
          await ui(
            target
              .locator(`.ag-header-cell[col-id="${column.id}"]`)
              .getByText(column.name, { exact: true }),
          ).toBeVisible();
          await ui(
            target.locator(`.ag-row [col-id="${column.id}"]`),
          ).toHaveCount(expected.length);
          for (const [index, row] of expected.entries()) {
            await ui(
              target.locator(
                `.ag-row[row-index="${index}"] [col-id="${column.id}"]`,
              ),
            ).toHaveText(row[column.name as keyof SheetRow]);
          }
        }
        await ui(
          target.getByRole("columnheader", { name: "discard", exact: true }),
        ).toHaveCount(0);
      };
      try {
        await test.step(
          "Open the owned dataset from the landing list",
          async () => {
            await page.goto(LANDING, { waitUntil: "domcontentloaded" });
            const link = page.getByRole("link", {
              name: own.name,
              exact: true,
            });
            await ui(link).toHaveText(own.name);
            await ui(page.getByText(foreign.name, { exact: true })).toHaveCount(
              0,
            );
            await link.click();
            await ui(page).toHaveURL(
              new RegExp(`/dashboard/develop/${own.id}(?:[/?]|$)`),
            );
            await ui(
              page.getByLabel(`Dataset ${own.name}. Click to copy the name.`, {
                exact: true,
              }),
            ).toBeVisible();
            await openPaste();
          },
          { timeout: UI_READY },
        );

        const before = await snapshot(own);
        expect(before.api.table).toEqual([]);
        expect(before.pg.rows).toEqual([]);
        expect(before.pg.cells).toEqual([]);
        expect(before.api.column_config.map((column) => column.name)).toEqual([
          "question",
        ]);
        await testInfo.attach(`seeded-columns-${own.id}`, {
          contentType: "application/json",
          body: JSON.stringify({
            datasetId: own.id,
            columnIds: before.api.column_config.map((column) => column.id),
          }),
        });
        await test.step(
          "Reject incomplete sheets without any writes",
          async () => {
            // pasteRows.js: strict physical-line/field diagnostics and object-record validation.
            const good = { question: `${own.marker}-kept`, sku: "00123" };
            const bad: { text: string; error: string }[] = [
              {
                text: `question,sku\n${own.marker},00123\nshort`,
                error: "Line 3: Expected 2 values, found 1.",
              },
              {
                text: `question,sku\n${own.marker},00123,extra`,
                error: "Line 2: Expected 2 values, found 3.",
              },
              {
                text: `question,sku\n"${own.marker},00123`,
                error: "Line 2, column 1: Unclosed quote.",
              },
              {
                text: `question,sku\n${own.marker}"bad,00123`,
                error: "Line 2, column 1: Quote inside an unquoted value.",
              },
              {
                text: `question,sku\n"${own.marker}"tail,00123`,
                error: "Line 2, column 1: Text after a closing quote.",
              },
            ];
            for (const invalid of [null, "scalar", 7, true, []]) {
              bad.push({
                text: JSON.stringify([good, invalid, good]),
                error: "Record 2: Expected a JSON object.",
              });
              bad.push({
                text: JSON.stringify({ rows: [good, invalid, good] }),
                error: "Record 2: Expected a JSON object.",
              });
            }
            // importFile.js JSONL reports each physical line, including malformed syntax.
            for (const invalid of [
              "{broken",
              "null",
              "[]",
              "7",
              "true",
              '"scalar"',
            ]) {
              bad.push({
                text: `${JSON.stringify(good)}\n${invalid}\n${JSON.stringify(good)}`,
                error: "Line 2: Not a JSON object",
              });
            }
            for (const item of bad) {
              await input.fill(item.text);
              await ui(dialog.getByTestId("paste-rows-error")).toHaveText(
                item.error,
              );
              await ui(dialog.getByTestId("paste-rows-reason")).toHaveText(
                item.error,
              );
              await ui(add).toBeDisabled();
              await ui(dialog.getByTestId("paste-rows-preview")).toHaveCount(0);
              expect(writes).toEqual([]);
              expect(await snapshot(own)).toEqual(before);
            }
          },
          { timeout: UI_READY },
        );

        await test.step(
          "Preview quoted CSV and retain the intentional Skip selection",
          async () => {
            await input.fill(csv);
            await preview(
              ["question", "sku", "discard"],
              [
                [csvRows[0].question, "00123", discarded],
                [csvRows[1].question, "00456", `${discarded}-again`],
              ],
            );
            const question = dialog.getByRole("combobox", {
              name: "Where question goes",
              exact: true,
            });
            const sku = dialog.getByRole("combobox", {
              name: "Where sku goes",
              exact: true,
            });
            const discard = dialog.getByRole("combobox", {
              name: "Where discard goes",
              exact: true,
            });
            await ui(question).toHaveText("question");
            await ui(sku).toHaveText("new column");
            await ui(discard).toHaveText("new column");
            await discard.click();
            await page
              .getByRole("option", { name: "Skip", exact: true })
              .click();
            await ui(discard).toHaveText("Skip");
            await discard.click();
            await page
              .getByRole("option", {
                name: "Create column “discard”",
                exact: true,
              })
              .click();
            await ui(discard).toHaveText("new column");
            await discard.click();
            await page
              .getByRole("option", { name: "Skip", exact: true })
              .click();
            // Reparse the same sheet while retaining the chosen header mapping.
            await input.fill(`${csv}\n`);
            await ui(discard).toHaveText("Skip");
            await ui(add).toHaveText("Add 2 rows · 1 new column");
            expect(writes).toEqual([]);
            expect(await snapshot(own)).toEqual(before);
          },
          { timeout: UI_READY },
        );

        await test.step(
          "Persist only the mapped CSV cells",
          async () => {
            await persist(csvRows, true);
            await assertGrid((await assertPersistence()).api);
          },
          { timeout: UI_READY },
        );
        await test.step(
          "Reload the persisted quoted values",
          async () => {
            const first = await assertPersistence();
            await page.reload({ waitUntil: "domcontentloaded" });
            await assertGrid(first.api);
            expect(await snapshot(own)).toEqual(first);
          },
          { timeout: UI_READY },
        );

        const append = async (text: string, rows: SheetRow[]) => {
          await openPaste();
          await input.fill(text);
          await preview(
            ["question", "sku"],
            rows.map((row) => [row.question, row.sku]),
          );
          await ui(
            dialog.getByRole("combobox", {
              name: "Where question goes",
              exact: true,
            }),
          ).toHaveText("question");
          await ui(
            dialog.getByRole("combobox", {
              name: "Where sku goes",
              exact: true,
            }),
          ).toHaveText("sku");
          await ui(add).toHaveText(
            `Add ${rows.length} ${rows.length === 1 ? "row" : "rows"}`,
          );
          await persist(rows, false);
          await assertGrid((await assertPersistence()).api);
        };
        await test.step(
          "Append quoted TSV using the existing columns",
          async () => {
            await append(`question\tsku\n"${own.marker}\ttab\nline"\t00007`, [
              { question: `${own.marker}\ttab\nline`, sku: "00007" },
            ]);
          },
          { timeout: UI_READY },
        );
        await test.step(
          "Append JSON collections using the existing columns",
          async () => {
            await append(
              JSON.stringify([
                { question: `${own.marker}-array`, sku: "00008" },
              ]),
              [{ question: `${own.marker}-array`, sku: "00008" }],
            );
            await append(
              JSON.stringify({
                rows: [{ question: `${own.marker}-wrapper`, sku: "00009" }],
              }),
              [{ question: `${own.marker}-wrapper`, sku: "00009" }],
            );
          },
          { timeout: UI_READY },
        );
        await test.step(
          "Append JSON lines using the existing columns",
          async () => {
            await append(
              `{"question":"${own.marker}-line-a","sku":"00010"}\n{"question":"${own.marker}-line-b","sku":"00011"}`,
              [
                { question: `${own.marker}-line-a`, sku: "00010" },
                { question: `${own.marker}-line-b`, sku: "00011" },
              ],
            );
          },
          { timeout: UI_READY },
        );

        await test.step(
          "Reopen the complete persisted sheet",
          async () => {
            // One bounded final consistency window per owner; no retries or fixed sleeps.
            await expect
              .poll(async () => values(await read(own)), POLL.CDC_VISIBLE)
              .toEqual(expected);
            await page.reload({ waitUntil: "domcontentloaded" });
            const final = await assertPersistence();
            await assertGrid(final.api);
            expect(
              writes.filter((write) => write.path === columnPath(own.id)),
            ).toHaveLength(1);
            expect(
              writes.filter((write) => write.path === rowsPath(own.id)),
            ).toHaveLength(0);
            expect(
              writes.filter((write) => write.path === versionsPath(own.id)),
            ).toHaveLength(5);
            completed.set(own.id, final);
            await testInfo.attach(`persisted-${own.id}`, {
              contentType: "application/json",
              body: JSON.stringify({
                datasetId: own.id,
                organizationId: own.actor.organizationId,
                workspaceId: own.actor.workspaceId,
                columnIds: final.api.column_config.map((column) => column.id),
                rowIds: final.api.table.map((row) => row.row_id),
                values: values(final.api),
                postgres: final.pg,
              }),
            });
          },
          { timeout: POLL.CDC_VISIBLE.timeout + UI_READY },
        );
      } finally {
        page.off("request", record);
        await context.close();
      }
    }

    // Current GetDatasetTableView, AddStaticColumnView and AddDataRowsView all use
    // _request_dataset_queryset and not_found. Older nearby walks' 400 is obsolete.
    const refusals = [
      { actor: scopes.ownerA, target: datasets[1] },
      { actor: scopes.ownerB, target: datasets[0] },
      {
        actor: scopes.withWorkspace(scopes.ownerA, scopes.emptyWorkspace.id),
        target: datasets[0],
      },
    ];
    for (const { actor, target } of refusals) {
      const baseline = await Promise.all(datasets.map(snapshot));
      const requests = [
        {
          method: "GET",
          path: tablePath(target.id),
          data: undefined,
          params: PAGE,
        },
        {
          method: "POST",
          path: columnPath(target.id),
          data: { new_column_name: `${prefix}-refused`, column_type: "text" },
          params: undefined,
        },
        {
          method: "POST",
          path: rowsPath(target.id),
          data: rowBody([{ question: `${prefix}-refused`, sku: "00999" }]),
          params: undefined,
        },
      ];
      for (const request of requests) {
        const result = await scopes.send(
          actor,
          request.method,
          request.path,
          request.data,
          request.params,
        );
        expect(result.status).toBe(404);
        const body = JSON.stringify(result.body);
        expect(body).not.toContain(target.name);
        for (const row of values(completed.get(target.id)!.api))
          expect(body).not.toContain(row.question);
        expect(await Promise.all(datasets.map(snapshot))).toEqual(baseline);
      }
      await testInfo.attach(
        `refused-${actor.organizationId}-${actor.workspaceId}-${target.id}`,
        {
          contentType: "application/json",
          body: JSON.stringify({
            targetDatasetId: target.id,
            organizationId: actor.organizationId,
            workspaceId: actor.workspaceId,
            statuses: [404, 404, 404],
          }),
        },
      );
    }
    // Successful writes came from both owners' real UI journeys; recheck owned reads
    // and every persisted record after all refusals, not just the targeted row count.
    for (const own of datasets)
      expect(await snapshot(own)).toEqual(completed.get(own.id));
  },
);
