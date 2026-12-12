import { test, expect } from "../../lib/scope-actors";
import { E2E } from "../../lib/env";
import { POLL } from "../../lib/state-probe";
import { flowAnnotation } from "../../lib/flow-meta";

// UNEXECUTED DRAFT: no browser, attach, managed or fallibility proof recorded.
// Requires the lead-owned generated upload contract and launch claim; no overrides.
// The legacy foreign table reader returns 400. Acceptance requires strict 404:
// do not weaken the refusals below to turn this draft into passing coverage.
// Routes: model_hub/urls.py. Wire bodies: serializers/contracts.py
// CreateDatasetFromLocalFileRequestSerializer and serializers/manual_dataset.py.
const UPLOAD = "/model-hub/develops/create-dataset-from-local-file/";
const CREATE = "/model-hub/develops/create-dataset-manually/";
const LIST = "/model-hub/develops/get-datasets/";
// e2e/README.md Writing a flow: one first-paint budget per UI step.
const UI_READY = 60_000;

// Envelopes pinned from views/datasets/create/file_upload.py and GetDatasetTableView.
type Created = {
  result: { dataset_id: string; rows_created: number; columns_created: number };
};
type Uploaded = {
  result: {
    dataset_id: string;
    dataset_name: string;
    estimated_rows: number;
    estimated_columns: number;
  };
};
type Progress = {
  result: {
    dataset_id: string;
    dataset_name: string;
    processing_status: string;
    is_completed: boolean;
    is_failed: boolean;
  };
};
type Table = {
  result: {
    column_config: { id: string; name: string; data_type: string }[];
    table: ({ row_id: string } & Record<string, unknown>)[];
  };
};
type Listed = {
  result: { datasets: { id: string; name: string }[]; total_count: number };
};
type StoredDataset = {
  id: string;
  name: string;
  organization_id: string;
  workspace_id: string;
  column_order: string[];
  dataset_config: {
    file_import_options: { flatten: boolean; parse_json: boolean };
  };
};
type StoredColumn = {
  id: string;
  dataset_id: string;
  name: string;
  data_type: string;
};
type StoredRow = { id: string; dataset_id: string; order: number };
type StoredCell = { row_id: string; column_id: string; value: string };

test(
  "Preview reversible file transforms and reopen exact imported values within the owning tenant",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "DSX-WALK-IN-13",
      area: "dsx-walks",
      userGoal:
        "Preview flattening and JSON-text parsing reversibly, import those exact values and retain tenant isolation after reopening the dataset",
      steps: [
        "seed an organization-B control dataset through the manual-create API and attach its identifiers",
        "preview an original synthetic CSV, enable both transforms, restore the original preview and enable them again",
        "submit the unchanged file with exact import_options and wait for worker completion",
        "inspect exact ordered columns and cells in the grid, table API and Postgres, then reload the grid",
        "require isolated lists and foreign progress/read/write 404 refusals, then re-read both owners unchanged",
      ],
      backendChecks: [
        "multipart upload contains the original CSV and exactly flatten=true and parse_json=true; progress completes for the minted id and name",
        "table API and ordered Postgres cells preserve the minted text, leading zeros and transformed numeric and text values",
        "Postgres dataset organization, workspace and dataset_config.file_import_options match the owner and selected options",
        "both owners see only their minted dataset; foreign progress, table reads and append are refused with 404 and owner snapshots stay unchanged",
      ],
    }),
  },
  async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
    test.setTimeout(600_000);
    // Eight UI steps * 60s + ASYNC_JOB 60s + 60s API/PG/provisioning headroom.
    // PG is read after completed atomic publication; this flow does not query CDC.
    const a = scopes.ownerA;
    const b = scopes.ownerB;
    expect(a.organizationId).not.toBe(b.organizationId);
    expect(a.workspaceId).not.toBe(b.workspaceId);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `e2e-transforms-${suffix}`;
    const controlName = `e2e-control-transforms-${suffix}`;
    const seeded = await scopes.send<Created>(b, "POST", CREATE, {
      dataset_name: controlName,
      model_type: "GenerativeLLM",
      number_of_rows: 0,
      number_of_columns: 1,
      columns: [{ name: "private_b", type: "text", role: "input" }],
    });
    expect(seeded.status).toBe(200);
    expect(seeded.body.result).toMatchObject({
      rows_created: 0,
      columns_created: 1,
    });
    const otherId = seeded.body.result.dataset_id;
    await testInfo.attach("seeded-control", {
      contentType: "application/json",
      body: JSON.stringify({
        datasetId: otherId,
        organizationId: b.organizationId,
        workspaceId: b.workspaceId,
      }),
    });

    // Synthetic CSV, as permitted by the approved flow plan and the existing upload walk.
    // Expectations are literal, not calculated with the product's parser.
    const csv = [
      "input,reference,payload",
      `question-alpha-${suffix},007,"{""score"":3,""reply"":""answer-alpha-${suffix}""}"`,
      `question-beta-${suffix},009,"{""score"":8,""reply"":""answer-beta-${suffix}""}"`,
      "",
    ].join("\n");
    const original = [
      [
        `question-alpha-${suffix}`,
        "007",
        `{"score":3,"reply":"answer-alpha-${suffix}"}`,
      ],
      [
        `question-beta-${suffix}`,
        "009",
        `{"score":8,"reply":"answer-beta-${suffix}"}`,
      ],
    ];
    const values = [
      [`question-alpha-${suffix}`, "007", "3", `answer-alpha-${suffix}`],
      [`question-beta-${suffix}`, "009", "8", `answer-beta-${suffix}`],
    ];
    // file_import_json._data_type and _cell: strings remain text, parsed integers
    // become integer columns and their stored cell values have JSON number spelling.
    const columns = [
      { name: "input", data_type: "text" },
      { name: "reference", data_type: "text" },
      { name: "payload.score", data_type: "integer" },
      { name: "payload.reply", data_type: "text" },
    ];
    const context = await scopes.openContext(browser, a);
    try {
      // Existing scope fixture requires localhost; allow only this stack's browser origins.
      const origins = new Set([
        new URL(E2E.appUrl).origin,
        new URL(E2E.apiUrl).origin,
      ]);
      await context.route("**/*", (route) =>
        origins.has(new URL(route.request().url()).origin)
          ? route.continue()
          : route.abort("blockedbyclient"),
      );
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.setViewportSize({ width: 1800, height: 1000 });
      await test.step(
        "Open the real file import dialog",
        async () => {
          await page.goto("/dashboard/develop", {
            waitUntil: "domcontentloaded",
          });
          await page
            .getByRole("button", { name: "New dataset", exact: true })
            .click();
          await page.getByText("Upload a file", { exact: true }).click();
        },
        { timeout: UI_READY },
      );

      // UploadFileModal.jsx, ImportPreviewPane.jsx and ImportFileExtras.jsx: existing
      // accessible dialog, file input, preview table and switch labels, no new hooks.
      const dialog = page.getByRole("dialog", {
        name: "Upload a file",
        exact: true,
      });
      const preview = dialog.getByRole("table", {
        name: "File preview",
        exact: true,
      });
      const flatten = dialog.getByLabel("Flatten nested objects", {
        exact: true,
      });
      const parseJson = dialog.getByLabel("Read JSON inside text cells", {
        exact: true,
      });
      const assertPreview = async (headers: string[], rows: string[][]) => {
        await expect(preview.getByRole("columnheader")).toHaveCount(
          headers.length + 1,
          { timeout: UI_READY },
        );
        await expect(preview.getByRole("columnheader").first()).toHaveText(
          "#",
          { timeout: UI_READY },
        );
        for (const [index, header] of headers.entries()) {
          await expect(
            preview
              .getByRole("columnheader")
              .nth(index + 1)
              .getByText(header, { exact: true }),
          ).toHaveText(header, { timeout: UI_READY });
        }
        await expect(preview.locator("tbody tr")).toHaveCount(rows.length, {
          timeout: UI_READY,
        });
        for (const [index, row] of rows.entries()) {
          await expect(
            preview.locator("tbody tr").nth(index).locator("td"),
          ).toHaveText([String(index + 1), ...row], { timeout: UI_READY });
        }
      };
      await test.step(
        "Inspect the untouched file preview",
        async () => {
          await dialog.locator('input[type="file"]').setInputFiles({
            name: "transforms.csv",
            mimeType: "text/csv",
            buffer: Buffer.from(csv),
          });
          await dialog
            .getByPlaceholder("Dataset name", { exact: true })
            .fill(name);
          await expect(flatten).not.toBeChecked({ timeout: UI_READY });
          await expect(parseJson).not.toBeChecked({ timeout: UI_READY });
          await assertPreview(["input", "reference", "payload"], original);
        },
        { timeout: UI_READY },
      );
      await test.step(
        "Preview both transforms together",
        async () => {
          await parseJson.check();
          await flatten.check();
          await assertPreview(
            columns.map((column) => column.name),
            values,
          );
        },
        { timeout: UI_READY },
      );
      await test.step(
        "Turn both transforms off and restore the original preview",
        async () => {
          await flatten.uncheck();
          await parseJson.uncheck();
          await assertPreview(["input", "reference", "payload"], original);
        },
        { timeout: UI_READY },
      );
      await test.step(
        "Select both transforms again for import",
        async () => {
          await parseJson.check();
          await flatten.check();
          await assertPreview(
            columns.map((column) => column.name),
            values,
          );
        },
        { timeout: UI_READY },
      );
      const id = await test.step(
        "Submit the original file and exact selected options",
        async () => {
          const pending = page.waitForResponse(
            (response) =>
              new URL(response.url()).pathname === UPLOAD &&
              response.request().method() === "POST",
            { timeout: UI_READY },
          );
          await dialog
            .getByRole("button", { name: "Import 2 rows", exact: true })
            .click();
          const response = await pending;
          expect(response.status()).toBe(200);
          const request = response.request();
          const body = request.postDataBuffer();
          expect(body).not.toBeNull();
          // Parse the captured multipart body with the platform reader, not the upload
          // builder, so file identity/content and the single options field are independent.
          const multipart = await new Response(new Uint8Array(body!), {
            headers: { "content-type": request.headers()["content-type"] },
          }).formData();
          expect(multipart.getAll("new_dataset_name")).toEqual([name]);
          expect(multipart.getAll("model_type")).toEqual(["GenerativeLLM"]);
          expect(multipart.getAll("import_options")).toHaveLength(1);
          expect(JSON.parse(String(multipart.get("import_options")))).toEqual({
            flatten: true,
            parse_json: true,
          });
          expect(multipart.getAll("file")).toHaveLength(1);
          const uploadedFile = multipart.get("file");
          expect(typeof uploadedFile).not.toBe("string");
          expect(uploadedFile).not.toBeNull();
          expect((uploadedFile as File).name).toBe("transforms.csv");
          expect(
            Buffer.from(await (uploadedFile as File).arrayBuffer()),
          ).toEqual(Buffer.from(csv));
          const uploaded = ((await response.json()) as Uploaded).result;
          expect(uploaded).toMatchObject({
            dataset_name: name,
            estimated_rows: 2,
            estimated_columns: 4,
          });
          expect(uploaded.dataset_id).not.toBe(otherId);
          await testInfo.attach("uploaded-identities", {
            contentType: "application/json",
            body: JSON.stringify({
              datasetId: uploaded.dataset_id,
              organizationId: a.organizationId,
              workspaceId: a.workspaceId,
              otherDatasetId: otherId,
              otherOrganizationId: b.organizationId,
              otherWorkspaceId: b.workspaceId,
            }),
          });
          return uploaded.dataset_id;
        },
        { timeout: UI_READY },
      );
      const progressPath = `/model-hub/develops/dataset-creation-progress/${id}/`;
      await expect
        .poll(async () => {
          const progress = await scopes.send<Progress>(a, "GET", progressPath);
          expect(progress.status).toBe(200);
          expect(progress.body.result.is_failed).toBe(false);
          return progress.body.result;
        }, POLL.ASYNC_JOB)
        .toMatchObject({
          dataset_id: id,
          dataset_name: name,
          processing_status: "completed",
          is_completed: true,
          is_failed: false,
        });

      const tablePath = `/model-hub/develops/${id}/get-dataset-table/`;
      // GetDatasetTableView pagination, shared with the existing dataset upload walk.
      const params = { current_page_index: 0, page_size: 25 };
      const read = async () => {
        const response = await scopes.send<Table>(
          a,
          "GET",
          tablePath,
          undefined,
          params,
        );
        expect(response.status).toBe(200);
        return response.body.result;
      };
      const stored = await read();
      expect(
        stored.column_config.map(({ name, data_type }) => ({
          name,
          data_type,
        })),
      ).toEqual(columns);
      expect(
        stored.table.map((row) =>
          stored.column_config.map(
            (column) => (row[column.id] as { cell_value: string }).cell_value,
          ),
        ),
      ).toEqual(values);
      const columnIds = stored.column_config.map((column) => column.id);
      const rowIds = stored.table.map((row) => row.row_id);
      expect(new Set(columnIds).size).toBe(4);
      expect(new Set(rowIds).size).toBe(2);
      await testInfo.attach("persisted-identities", {
        contentType: "application/json",
        body: JSON.stringify({
          datasetId: id,
          rowIds,
          columnIds,
        }),
      });

      // models/develop_dataset.py: Dataset.column_order and Row.order define storage
      // order. Read both minted datasets so foreign attempts cannot silently mutate B.
      const storage = async () => ({
        datasets: await probe.pg<StoredDataset>(
          `SELECT id, name, organization_id, workspace_id, column_order, dataset_config
        FROM model_hub_dataset WHERE id=ANY($1::uuid[]) AND NOT deleted ORDER BY id`,
          [[id, otherId]],
        ),
        columns: await probe.pg<StoredColumn>(
          `SELECT c.id, c.dataset_id, c.name, c.data_type FROM model_hub_column c
        JOIN model_hub_dataset d ON d.id=c.dataset_id WHERE d.id=ANY($1::uuid[]) AND NOT c.deleted
        ORDER BY d.id, array_position(d.column_order, c.id::text)`,
          [[id, otherId]],
        ),
        rows: await probe.pg<StoredRow>(
          `SELECT id, dataset_id, "order" FROM model_hub_row
        WHERE dataset_id=ANY($1::uuid[]) AND NOT deleted ORDER BY dataset_id, "order", id`,
          [[id, otherId]],
        ),
        cells: await probe.pg<StoredCell>(
          `SELECT c.row_id, c.column_id, c.value FROM model_hub_cell c
        JOIN model_hub_row r ON r.id=c.row_id JOIN model_hub_dataset d ON d.id=c.dataset_id
        WHERE c.dataset_id=ANY($1::uuid[]) AND r.dataset_id=c.dataset_id AND NOT c.deleted AND NOT r.deleted
        ORDER BY d.id, r."order", array_position(d.column_order, c.column_id::text)`,
          [[id, otherId]],
        ),
      });
      const snapshot = await storage();
      expect(snapshot.datasets).toHaveLength(2);
      const owned = snapshot.datasets.find((dataset) => dataset.id === id)!;
      const control = snapshot.datasets.find(
        (dataset) => dataset.id === otherId,
      )!;
      expect(owned).toMatchObject({
        id,
        name,
        organization_id: a.organizationId,
        workspace_id: a.workspaceId,
        column_order: columnIds,
      });
      // Persisted key pinned from file_import_transforms.OPTIONS_KEY and immutable API tests.
      expect(owned.dataset_config.file_import_options).toEqual({
        flatten: true,
        parse_json: true,
      });
      expect(control).toMatchObject({
        id: otherId,
        name: controlName,
        organization_id: b.organizationId,
        workspace_id: b.workspaceId,
      });
      expect(
        snapshot.columns.filter((column) => column.dataset_id === id),
      ).toEqual(
        stored.column_config.map(
          ({ id: columnId, name: columnName, data_type }) => ({
            id: columnId,
            dataset_id: id,
            name: columnName,
            data_type,
          }),
        ),
      );
      expect(snapshot.rows).toEqual(
        rowIds.map((rowId, index) => ({
          id: rowId,
          dataset_id: id,
          order: index,
        })),
      );
      expect(snapshot.cells).toEqual(
        values.flatMap((row, index) =>
          row.map((value, col) => ({
            row_id: rowIds[index],
            column_id: columnIds[col],
            value,
          })),
        ),
      );

      for (const reload of [false, true]) {
        await test.step(
          reload
            ? "Reload and inspect the exact transformed grid"
            : "Inspect the completed transformed grid",
          async () => {
            if (reload) await page.reload({ waitUntil: "domcontentloaded" });
            await expect(dialog).toBeHidden({ timeout: UI_READY });
            await expect(page).toHaveURL(
              new RegExp(`/dashboard/develop/${id}(?:[/?]|$)`),
              { timeout: UI_READY },
            );
            // Classic dataset AG Grid uses persisted column UUIDs; no synthetic test hooks.
            for (const [index, column] of stored.column_config.entries()) {
              await expect(
                page
                  .locator(`.ag-header-cell[col-id="${column.id}"]`)
                  .getByText(column.name, { exact: true }),
              ).toHaveText(column.name, { timeout: UI_READY });
              await expect(
                page.locator(`.ag-row [col-id="${column.id}"]`),
              ).toHaveText(
                values.map((row) => row[index]),
                { timeout: UI_READY },
              );
            }
            await expect(
              page
                .locator(".ag-header-cell")
                .getByText("payload", { exact: true }),
            ).toHaveCount(0, { timeout: UI_READY });
          },
          { timeout: UI_READY },
        );
      }
      expect(await read()).toEqual(stored);

      const controlPath = `/model-hub/develops/${otherId}/get-dataset-table/`;
      const controlBefore = await scopes.send<Table>(
        b,
        "GET",
        controlPath,
        undefined,
        params,
      );
      expect(controlBefore.status).toBe(200);
      expect(controlBefore.body.result.table).toEqual([]);
      expect(
        controlBefore.body.result.column_config.map(({ name, data_type }) => ({
          name,
          data_type,
        })),
      ).toEqual([{ name: "private_b", data_type: "text" }]);
      expect(
        snapshot.columns.filter((column) => column.dataset_id === otherId),
      ).toEqual(
        controlBefore.body.result.column_config.map(
          ({ id: columnId, name: columnName, data_type }) => ({
            id: columnId,
            dataset_id: otherId,
            name: columnName,
            data_type,
          }),
        ),
      );
      for (const [actor, ownId, ownName, foreignName] of [
        [a, id, name, controlName],
        [b, otherId, controlName, name],
      ] as const) {
        const listed = await scopes.send<Listed>(
          actor,
          "GET",
          LIST,
          undefined,
          { search_text: suffix, page: 0, page_size: 25 },
        );
        expect(listed.status).toBe(200);
        expect(listed.body.result.total_count).toBe(1);
        expect(
          listed.body.result.datasets.map(({ id, name }) => ({ id, name })),
        ).toEqual([{ id: ownId, name: ownName }]);
        const foreign = await scopes.send<Listed>(
          actor,
          "GET",
          LIST,
          undefined,
          { search_text: foreignName, page: 0, page_size: 25 },
        );
        expect(foreign.status).toBe(200);
        expect(foreign.body.result.datasets).toEqual([]);
        expect(foreign.body.result.total_count).toBe(0);
      }
      // Soft assertions still fail; they merely let the unchanged-state checks run
      // after a legacy 400. No expected-failure marker, 400 allowance or skip.
      expect.soft((await scopes.send(b, "GET", progressPath)).status).toBe(404);
      expect
        .soft(
          (await scopes.send(b, "GET", tablePath, undefined, params)).status,
        )
        .toBe(404);
      expect
        .soft(
          (await scopes.send(a, "GET", controlPath, undefined, params)).status,
        )
        .toBe(404);
      expect
        .soft(
          (
            await scopes.send(
              b,
              "POST",
              `/model-hub/develops/${id}/add_empty_rows/`,
              { num_rows: 1 },
            )
          ).status,
        )
        .toBe(404);
      expect(await read()).toEqual(stored);
      expect(
        await scopes.send<Table>(b, "GET", controlPath, undefined, params),
      ).toEqual(controlBefore);
      expect(await storage()).toEqual(snapshot);
    } finally {
      await context.close();
      // scopeActors and scopeProbe fixtures dispose their clients and probes.
    }
  },
);
