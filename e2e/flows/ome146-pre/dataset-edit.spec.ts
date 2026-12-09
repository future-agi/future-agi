import type { Locator, Page } from "@playwright/test";
import { ApiError } from "../../lib/api-client";
import type { ApiClient } from "../../lib/api-client";
import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { areaRecorder, WALK_VIEWPORTS, walkStep, vpLabel } from "./walk-kit";

type Walk = Parameters<Parameters<typeof walkStep>[4]>[0];
type Recorder = ReturnType<typeof areaRecorder>;
type Column = { id: string; name: string };
type Row = { row_id: string; order: number } & Record<string, unknown>;
type Table = { column_config: Column[]; table: Row[] };
type Seed = {
  name: string;
  id?: string;
  columns?: Column[];
  rowIds?: string[];
};

// blank-grid.spec.ts and dataset-schema.spec.ts pin the manual-create and cell-write payloads.
const CREATE = "/model-hub/develops/create-dataset-manually/";
const developApi = (id: string, action: string) =>
  `/model-hub/develops/${id}/${action}/`;
const readTable = async (api: ApiClient, id: string) =>
  (
    await api.get<{ result: Table }>(developApi(id, "get-dataset-table"), {
      current_page_index: 0,
      page_size: 25,
    })
  ).result;
// routes/paths.js and DevelopView.jsx: the list and the dataset's Data tab.
const LIST = "/dashboard/develop";
const gridUrl = (id: string) => `${LIST}/${encodeURIComponent(id)}?tab=data`;
const COLUMNS = [
  { name: "question", type: "text", role: "input" },
  { name: "expected", type: "text", role: "expected" },
];
const ROWS = [
  ["Where is my order?", "Share the tracking link"],
  ["Can I change my address?", "Check shipment status"],
  ["How do I return an item?", "Explain the return window"],
];
const EDITED = "Where can I track my order?";
const CANCELLED = "Temporary wording to discard";
const NEW_COLUMN = "review_notes";
const READY = 20_000;
const ACTION = 5_000;

// Only copy the status/path, not a Playwright request dump or arbitrary API body.
const errorFact = (error: unknown) =>
  error instanceof ApiError
    ? `HTTP ${error.status} ${error.path}`
    : error instanceof Error
      ? error.name
      : "unknown error";

async function seedDataset(
  api: ApiClient,
  rec: Recorder,
  label: string,
  name: string,
) {
  const seed: Seed = { name };
  rec.seeds[label] = seed;
  try {
    const { result } = await api.post<{ result: { dataset_id: string } }>(
      CREATE,
      {
        dataset_name: name,
        model_type: "GenerativeLLM",
        number_of_rows: ROWS.length,
        number_of_columns: COLUMNS.length,
        columns: COLUMNS,
      },
    );
    expect(result?.dataset_id).toBeTruthy();
    seed.id = result.dataset_id;
    const table = await readTable(api, seed.id);
    seed.columns = table.column_config;
    seed.rowIds = table.table
      .slice()
      .sort((a, b) => a.order - b.order)
      .map((row) => row.row_id);
    expect(seed.rowIds).toHaveLength(ROWS.length);
    expect(seed.columns.map((column) => column.name)).toEqual(
      COLUMNS.map((column) => column.name),
    );
  } catch (error) {
    rec.issues.push(
      `${label}: dataset creation/table seed failed (${errorFact(error)})`,
    );
  }
  if (!seed.id || !seed.columns || !seed.rowIds) return seed;
  for (const [i, rowId] of seed.rowIds.slice(0, ROWS.length).entries()) {
    for (const [j, column] of COLUMNS.entries()) {
      const columnId = seed.columns.find((c) => c.name === column.name)?.id;
      if (!columnId) continue;
      try {
        await api.post(developApi(seed.id, "update_cell_value"), {
          row_id: rowId,
          column_id: columnId,
          new_value: ROWS[i][j],
        });
      } catch (error) {
        rec.issues.push(
          `${label}: row ${i + 1} ${column.name} seed failed (${errorFact(error)})`,
        );
      }
    }
  }
  return seed;
}

const datasetEntry = (page: Page, name: string) =>
  page
    .getByRole("link", { name, exact: true })
    .or(page.getByRole("button", { name: `Open ${name}`, exact: true }));
const pendingChanges = (page: Page) =>
  page.getByRole("status", { name: "Unsaved changes", exact: true });
// DevelopDataV2 pins AG Grid row-id to row_id; col-id is the returned column UUID.
const rowInGrid = (page: Page, rowId: string) =>
  page.locator(`.ag-row[row-id=${JSON.stringify(rowId)}]`);
const dataCell = (page: Page, rowId: string, columnId: string) =>
  rowInGrid(page, rowId).locator(`[col-id=${JSON.stringify(columnId)}]`);
const go = (page: Page, path: string) =>
  page.goto(path, { waitUntil: "domcontentloaded", timeout: READY });

async function openGrid(w: Walk, seed: Seed) {
  await go(w.page, seed.id ? gridUrl(seed.id) : LIST);
  return waitForGrid(w, seed);
}

async function waitForGrid(w: Walk, seed: Seed) {
  if (!seed.id) {
    w.note(
      "Dataset ID unavailable after seeding; showing the datasets page instead.",
    );
    await w.shot("no-dataset");
    return false;
  }
  const cell =
    seed.rowIds?.[0] && seed.columns?.[0]?.id
      ? dataCell(w.page, seed.rowIds[0], seed.columns[0].id)
      : w.page.locator(
          ".dataset-table .ag-center-cols-container .ag-row[row-id]",
        );
  if (await w.wait(cell, "Dataset grid with seeded rows", READY)) return true;
  await w.shot("grid-unavailable");
  return false;
}

async function inspectTable(w: Walk, api: ApiClient, id: string) {
  try {
    return await readTable(api, id);
  } catch (error) {
    w.note(`Table readback unavailable (${errorFact(error)})`);
  }
}

function cellValue(table: Table, rowId: string, columnId: string) {
  const cell = table.table.find((row) => row.row_id === rowId)?.[columnId] as
    { cell_value?: unknown } | undefined;
  return cell?.cell_value ?? null;
}

async function hidden(w: Walk, locator: Locator, label: string) {
  try {
    await locator.first().waitFor({ state: "hidden", timeout: READY });
    w.reach(label);
  } catch {
    w.note(`${label}: still visible`);
  }
}

async function questionEditor(w: Walk, seed: Seed, index: number) {
  const rowId = seed.rowIds?.[index];
  const columnId = seed.columns?.find(
    (column) => column.name === "question",
  )?.id;
  if (!rowId || !columnId) {
    w.note("Question row or column ID unavailable from the seed");
    await w.shot("edit-unavailable");
    return;
  }
  const cell = dataCell(w.page, rowId, columnId);
  try {
    await cell.dblclick({ timeout: ACTION });
  } catch {
    w.note("Question cell was not hittable for a double-click");
    await w.shot("edit-unavailable");
    return;
  }
  // TextCellEditor.js is the desktop popup; TextCellSheet.jsx labels its phone input by column.
  const sheet = w.page.getByRole("textbox", { name: "question", exact: true });
  const editor = sheet.or(
    w.page.getByRole("textbox", { name: "Edit question", exact: true }),
  );
  if (!(await w.wait(editor, "Question cell editor"))) {
    await w.shot("edit-unavailable");
    return;
  }
  return {
    cell,
    editor: editor.first(),
    sheet: await sheet.isVisible(),
    rowId,
    columnId,
  };
}

async function saveVersion(w: Walk) {
  const review = pendingChanges(w.page).getByRole("button", {
    name: "Review & save version",
    exact: true,
  });
  if (!(await w.click(review, "Review & save version"))) return false;
  const submit = w.page.getByTestId("save-version-submit");
  await w.wait(submit, "Save version dialog");
  await w.shot("review-version");
  if (!(await w.click(submit, "Save version"))) return false;
  await hidden(w, submit, "Save version dialog closed");
  return true;
}

// These are the supported real write paths in versioned and classic builds.
function recordWrites(w: Walk, id: string) {
  const watched = new Set([
    `/model-hub/datasets/${id}/versions/`,
    developApi(id, "update_cell_value"),
    developApi(id, "add_empty_rows"),
    developApi(id, "add_static_column"),
  ]);
  w.page.on("response", (response) => {
    const path = new URL(response.url()).pathname;
    if (response.request().method() === "POST" && watched.has(path)) {
      w.note(`POST ${path}: HTTP ${response.status()}`);
    }
  });
}

async function closeRow(w: Walk) {
  // RowPanelShell uses Back to rows on phones, Close on desktop.
  const panel = w.page.getByTestId("row-panel");
  const back = panel.getByRole("button", { name: "Back to rows", exact: true });
  if (
    await w.click(
      (await back.isVisible())
        ? back
        : panel.getByRole("button", { name: "Close", exact: true }),
      "Close Row view",
    )
  ) {
    await hidden(w, panel, "Row view closed");
  }
}

test(
  "OME-E2E-001: record the dataset editing walk",
  {
    tag: ["@flow", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "OME-E2E-001",
      area: "ome146-pre",
      userGoal:
        "Find a dataset, update its contents and inspect a row without losing a saved value when cancelling an edit",
      steps: [
        "browse and search the datasets list",
        "open the dataset grid",
        "edit and save a text cell",
        "add one blank row",
        "add a text column",
        "open and close Row view",
        "cancel an unsaved cell edit",
      ],
      browserChecks: [
        "Record-only: save screenshots and observations for human review on desktop light, phone light and desktop dark; no product assertions",
      ],
    }),
  },
  async ({ actor, context }, testInfo) => {
    test.setTimeout(1_200_000);
    const rec = areaRecorder("dataset-edit", process.env.E2E_ARM ?? "base");
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    // Mutations in one viewport must not alter the starting data for other viewports.
    const seeds: Seed[] = [];
    for (const [index, viewport] of WALK_VIEWPORTS.entries()) {
      seeds.push(
        await seedDataset(
          actor.api,
          rec,
          vpLabel(viewport),
          `Support QA ${suffix}-${index + 1}`,
        ),
      );
      rec.save();
    }

    for (const [index, viewport] of WALK_VIEWPORTS.entries()) {
      const seed = seeds[index];
      await walkStep(context, rec, "01-datasets-list", viewport, async (w) => {
        await go(w.page, LIST);
        const entry = datasetEntry(w.page, seed.name);
        await w.wait(
          seed.id
            ? entry
            : w.page.getByRole("button", { name: "New dataset", exact: true }),
          "Datasets landing",
          READY,
        );
        await w.shot("landing");
        if (!seed.id) return;
        const search = w.page.getByRole("textbox", {
          name: "Search datasets",
          exact: true,
        });
        if (!(await w.wait(search, "Dataset search"))) return;
        const noMatch = `no-dataset-${suffix}`;
        await search.fill(noMatch, { timeout: ACTION });
        await w.wait(
          w.page.getByText(`No datasets match "${noMatch}"`, { exact: true }),
          "No matching datasets",
        );
        await w.shot("no-match");
        if (
          await w.click(
            w.page.getByRole("button", { name: "Clear search", exact: true }),
            "Clear search",
          )
        ) {
          await w.wait(entry, "Seeded dataset visible again");
          await w.shot("search-cleared");
        }
      });

      await walkStep(context, rec, "02-open-grid", viewport, async (w) => {
        await go(w.page, LIST);
        const entry = datasetEntry(w.page, seed.name);
        if (
          !seed.id ||
          !(await w.wait(entry, "Dataset link or phone card", READY)) ||
          !(await w.click(entry, "Open dataset"))
        ) {
          await w.shot("list-open-unavailable");
          if (!seed.id) return;
          w.note(
            "Using the seeded dataset URL after the list entry could not be opened",
          );
          await go(w.page, gridUrl(seed.id));
        }
        if (await waitForGrid(w, seed)) await w.shot("grid-landing");
      });

      await walkStep(context, rec, "03-edit-cell", viewport, async (w) => {
        if (!(await openGrid(w, seed)) || !seed.id) return;
        recordWrites(w, seed.id);
        const edit = await questionEditor(w, seed, 0);
        if (!edit) return;
        w.note(
          `Editor opened with ${JSON.stringify(await edit.editor.inputValue({ timeout: ACTION }))}`,
        );
        await edit.editor.fill(EDITED, { timeout: ACTION });
        await w.shot("editing");
        if (edit.sheet) {
          if (
            !(await w.click(
              w.page.getByRole("button", { name: "Save", exact: true }),
              "Save the cell editor",
            ))
          )
            return;
        } else {
          await edit.editor.press("Enter", { timeout: ACTION });
        }
        await hidden(w, edit.editor, "Cell editor closed");
        if (await pendingChanges(w.page).isVisible()) {
          await w.shot("pending-edit");
          await saveVersion(w);
        }
        await w.wait(
          edit.cell.getByText(EDITED, { exact: true }),
          "Updated text in grid",
        );
        await w.shot("after-save");
        const table = await inspectTable(w, actor.api, seed.id);
        if (table)
          w.note(
            `Saved question from table API: ${JSON.stringify(cellValue(table, edit.rowId, edit.columnId))}`,
          );
      });

      await walkStep(context, rec, "04-add-blank-row", viewport, async (w) => {
        if (!(await openGrid(w, seed)) || !seed.id) return;
        recordWrites(w, seed.id);
        if (
          !(await w.click(
            w.page.getByRole("button", { name: "Add rows", exact: true }),
            "Open Add rows",
          ))
        ) {
          await w.shot("add-rows-unavailable");
          return;
        }
        await w.shot("row-options");
        if (
          !(await w.click(
            w.page.getByText("Add a blank row", { exact: true }),
            "Add a blank row",
          ))
        )
          return;
        // AddRowDrawer can stage a new row immediately or open SetEmptyRow's count dialog.
        const countDialog = w.page
          .getByRole("dialog")
          .filter({ hasText: "Add empty rows" });
        const draft = w.page.getByTestId("row-panel");
        if (
          !(await w.wait(
            countDialog.or(draft),
            "Blank row count dialog or draft Row view",
          ))
        ) {
          await w.shot("blank-row-unavailable");
          return;
        }
        if (await countDialog.isVisible()) {
          if (
            !(await w.click(
              countDialog.getByLabel("No. of rows to create", { exact: true }),
              "Choose a row count",
            ))
          )
            return;
          if (
            !(await w.click(
              w.page.getByRole("menuitem", { name: "1", exact: true }),
              "Choose exactly one row",
            ))
          )
            return;
          await w.shot("one-row-confirmation");
          if (
            !(await w.click(
              countDialog.getByRole("button", {
                name: "Add rows",
                exact: true,
              }),
              "Confirm add rows",
            ))
          )
            return;
          await hidden(w, countDialog, "Add empty rows dialog closed");
        } else {
          await w.shot("draft-row");
          await closeRow(w);
          await saveVersion(w);
        }
        const table = await inspectTable(w, actor.api, seed.id);
        if (table && seed.rowIds) {
          const added = table.table.filter(
            (row) => !seed.rowIds?.includes(row.row_id),
          );
          w.note(
            `Table API: ${table.table.length} rows; ${added.length} new row(s), values ${JSON.stringify(
              added.map((row) =>
                table.column_config.map((column) =>
                  cellValue(table, row.row_id, column.id),
                ),
              ),
            )}`,
          );
          if (added[0])
            await w.wait(rowInGrid(w.page, added[0].row_id), "New row in grid");
        }
        await w.shot("after-add-row");
      });

      await walkStep(context, rec, "05-add-column", viewport, async (w) => {
        if (!(await openGrid(w, seed)) || !seed.id) return;
        recordWrites(w, seed.id);
        // DevelopDataRightSection puts the static Add column action in More at every width.
        if (
          !(await w.click(
            w.page.getByRole("button", { name: "More actions", exact: true }),
            "Grid More actions",
          ))
        ) {
          await w.shot("add-column-unavailable");
          return;
        }
        await w.shot("more-actions");
        if (
          !(await w.click(
            w.page.getByRole("menuitem", { name: /^Add column\b/i }),
            "Add column",
          ))
        )
          return;
        const types = w.page.getByRole("dialog", {
          name: "Add Columns",
          exact: true,
        });
        await w.wait(types, "Add Columns type picker");
        await w.shot("column-types");
        if (
          !(await w.click(
            types.getByRole("button", { name: "Text", exact: true }),
            "Text column type",
          ))
        )
          return;
        const form = w.page.getByRole("dialog", {
          name: "Text Column",
          exact: true,
        });
        const name = form.getByRole("textbox", {
          name: "Column name",
          exact: true,
        });
        if (!(await w.wait(name, "Column name field"))) return;
        await name.fill(NEW_COLUMN, { timeout: ACTION });
        await w.shot("column-form");
        if (
          !(await w.click(
            form.getByRole("button", { name: "Add Column", exact: true }),
            "Confirm Add Column",
          ))
        )
          return;
        await hidden(w, form, "Add Column dialog closed");
        await w.shot("after-add-column");
        const table = await inspectTable(w, actor.api, seed.id);
        if (table)
          w.note(
            `Table API columns: ${table.column_config.map((column) => column.name).join(", ")}`,
          );
        const header = w.page
          .getByRole("columnheader")
          .filter({ hasText: NEW_COLUMN });
        // A phone grid virtualizes off-screen headers. Scroll the real grid, not the page.
        const horizontal = w.page.locator(
          ".dataset-table .ag-body-horizontal-scroll-viewport",
        );
        if (!(await header.isVisible()) && (await horizontal.count())) {
          for (const fraction of [0.25, 0.5, 0.75, 1]) {
            await horizontal.evaluate(
              (el, f) => {
                el.scrollLeft = f * (el.scrollWidth - el.clientWidth);
              },
              fraction,
              { timeout: ACTION },
            );
            if (await header.isVisible()) break;
          }
        }
        if (await w.wait(header, "Added column header in grid")) {
          await header.scrollIntoViewIfNeeded({ timeout: ACTION });
          await w.shot("new-column-in-grid");
        }
      });

      await walkStep(context, rec, "06-row-detail", viewport, async (w) => {
        if (!(await openGrid(w, seed))) return;
        const rowId = seed.rowIds?.[0];
        if (!rowId) {
          w.note("Row ID unavailable; no known row to open");
          await w.shot("row-unavailable");
          return;
        }
        const rowNumber = dataCell(w.page, rowId, "system:order");
        const questionId = seed.columns?.find(
          (column) => column.name === "question",
        )?.id;
        const target =
          (await rowNumber.isVisible()) || !questionId
            ? rowNumber
            : dataCell(w.page, rowId, questionId);
        const panel = w.page.getByTestId("row-panel");
        await w.click(target, "Open first row from the grid");
        await w.wait(
          panel.getByRole("button", { name: `Copy ID ${rowId}`, exact: true }),
          "Row view with seeded row ID",
          READY,
        );
        await w.shot("row-detail");
        if (await panel.isVisible()) {
          await closeRow(w);
          await w.shot("back-to-grid");
        }
      });

      await walkStep(context, rec, "07-cancel-edit", viewport, async (w) => {
        if (!(await openGrid(w, seed)) || !seed.id) return;
        recordWrites(w, seed.id);
        const edit = await questionEditor(w, seed, 1);
        if (!edit) return;
        const original = await edit.editor.inputValue({ timeout: ACTION });
        w.note(
          `Value before cancellation attempt: ${JSON.stringify(original)}`,
        );
        await edit.editor.fill(CANCELLED, { timeout: ACTION });
        await w.shot("uncommitted-edit");
        if (edit.sheet) {
          if (
            !(await w.click(
              w.page.getByRole("button", { name: "Cancel", exact: true }),
              "Cancel the cell editor",
            ))
          )
            return;
        } else {
          await edit.editor.press("Escape", { timeout: ACTION });
          w.reach("Pressed Escape in cell editor");
        }
        await hidden(w, edit.editor, "Cell editor closed after cancel");
        await w.shot("after-cancel");
        w.note(
          `Pending changes visible after cancel: ${await pendingChanges(w.page).isVisible()}`,
        );
        const table = await inspectTable(w, actor.api, seed.id);
        if (table)
          w.note(
            `Question after cancel from table API: ${JSON.stringify(cellValue(table, edit.rowId, edit.columnId))}`,
          );
      });
    }
  },
);
