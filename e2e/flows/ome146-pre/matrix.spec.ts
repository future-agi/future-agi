import { createHash, randomUUID } from "node:crypto";
import { setTimeout as pause } from "node:timers/promises";
import type { APIRequestContext, Locator, Page } from "@playwright/test";
import { ApiError } from "../../lib/api-client";
import { E2E } from "../../lib/env";
import { expect, test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { sendTrace } from "../../lib/otlp";
import type { TestActor } from "../../lib/provisioning";
import { POLL } from "../../lib/state-probe";
import { areaRecorder, WALK_VIEWPORTS, walkStep } from "./walk-kit";

type Recorder = ReturnType<typeof areaRecorder>;
type Walk = Parameters<Parameters<typeof walkStep>[4]>[0];
type Envelope<T> = { result: T };
type Pair = { dataset?: string; runs?: [string, string] };

// Public SDK upload from ome146-finish-b-managed.spec.ts (seedSdk); binary
// metric values and run headers from dsx-walks/exp.results.summary.spec.ts.
const RUNS = "/model-hub/experiment-runs/";
const datasetApi = (dataset: string, resource: string) =>
  `/model-hub/datasets/${dataset}/${resource}/`;
const READY = 30_000;

async function seedIssue(rec: Recorder, label: string, error: unknown) {
  const problem =
    error instanceof ApiError
      ? `HTTP ${error.status} ${error.path}${
          error.status === 400 && error.path.endsWith("/results/")
            ? `: ${JSON.stringify(error.body).slice(0, 500)}`
            : ""
        }`
      : error instanceof Error
        ? error.message.split("\n")[0].slice(0, 240)
        : "Unknown error";
  rec.issues.push(`${label}: ${problem}`);
  rec.save();
  if (error instanceof ApiError && error.status === 429) await pause(60_000);
}

async function seedSdkMatrix(
  actor: TestActor,
  collector: APIRequestContext,
  rec: Recorder,
  pair: Pair,
  stem: string,
) {
  const dataset = (
    await actor.api.post<Envelope<{ dataset_id: string }>>(
      "/model-hub/develops/create-dataset-manually/",
      {
        dataset_name: `${stem} Invoice review`,
        model_type: "GenerativeLLM",
        number_of_rows: 2,
        number_of_columns: 1,
      },
    )
  ).result.dataset_id;
  pair.dataset = dataset;
  rec.seeds.dataset = dataset;
  rec.save();
  const table = (
    await actor.api.get<
      Envelope<{
        table: { row_id: string }[];
        column_config: { id: string }[];
      }>
    >(`/model-hub/develops/${dataset}/get-dataset-table/`, {
      page_size: 25,
      current_page_index: 0,
    })
  ).result;
  expect(table.table).toHaveLength(2);
  const examples = table.table.map(({ row_id }, i) => ({
    example_id: randomUUID(),
    legacy_row_id: row_id,
    input: {
      question:
        i === 0
          ? "Check an invoice with a missing order number"
          : "Confirm a matching invoice",
    },
    expected: {
      answer: i === 0 ? "Request the order number" : "Confirm the invoice",
    },
  }));
  for (const example of examples) {
    await actor.api.post(`/model-hub/develops/${dataset}/update_cell_value/`, {
      row_id: example.legacy_row_id,
      column_id: table.column_config[0].id,
      new_value: example.input.question,
    });
  }
  const { id: version } = (
    await actor.api.post<Envelope<{ id: string }>>(
      datasetApi(dataset, "versions"),
      { description: "Invoice review comparison", items: examples },
    )
  ).result;
  const metric = (
    await actor.api.post<
      Envelope<{ metric_id: string; evaluator_version_id: string }>
    >(datasetApi(dataset, "external-metrics"), {
      name: "Correct invoice action",
      output_type: "pass_fail",
      higher_is_better: true,
      source_hash: createHash("sha256").update(`${stem}-scorer`).digest("hex"),
    })
  ).result;
  const ids: [string, string] = [randomUUID(), randomUUID()];
  const headers: { id: string; label: string; name: string }[] = [];
  const traces: {
    run: string;
    example: string;
    traceId: string;
    rootSpanId: string;
  }[] = [];
  Object.assign(rec.seeds, {
    version,
    examples,
    metric,
    runs: headers,
    traces,
  });

  // Optional trace transport: keep the two scored runs usable if the collector refuses.
  const { apiKey, secretKey } = actor;
  const localCollector = ["localhost", "127.0.0.1", "[::1]"].includes(
    new URL(E2E.collectorUrl).hostname,
  );
  let traceAvailable = localCollector && Boolean(apiKey && secretKey);
  if (!traceAvailable)
    rec.issues.push(
      "SDK traces: missing scoped credentials or non-loopback collector",
    );
  for (const [lane, run] of ids.entries()) {
    const name =
      lane === 0 ? "Invoice review baseline" : "Fast invoice review candidate";
    const plan = examples.map(({ example_id }) => ({
      example_id,
      trial_number: 1,
    }));
    const header = (
      await actor.api.post<Envelope<{ id: string; label: string }>>(RUNS, {
        run_id: run,
        dataset_version_id: version,
        expected_items: plan,
        evaluator_metric_ids: [metric.metric_id],
        metadata: { name },
      })
    ).result;
    expect(header.id).toBe(run);
    headers.push({ id: run, label: header.label, name });
    const items = [];
    for (const [i, planned] of plan.entries()) {
      const regressed = lane === 1 && i === 0;
      const output = regressed
        ? "Approved without checking the order number."
        : examples[i].expected.answer;
      let traceRef: { trace_id: string; root_span_id: string } | undefined;
      if (traceAvailable && apiKey && secretKey) {
        try {
          const trace = await sendTrace(collector, {
            collectorUrl: E2E.collectorUrl,
            apiKey,
            secretKey,
            headers: {
              Authorization: `Basic ${Buffer.from(`${apiKey}:${secretKey}`).toString("base64")}`,
            },
            projectName: `${stem}-paths`,
            resourceAttributes: { project_type: "observe" },
            rootName: "Review invoice",
            childName: regressed ? "Approve invoice" : "Verify order number",
            rootAttributes: {
              "fi.experiment.run_id": run,
              "fi.experiment.example_id": planned.example_id,
              "input.value": examples[i].input.question,
              "output.value": output,
            },
            childAttributes: {
              "input.value": "Invoice reference",
              "output.value": output,
            },
          });
          traceRef = {
            trace_id: trace.traceId,
            root_span_id: trace.spanIds[0],
          };
          traces.push({
            run,
            example: planned.example_id,
            traceId: traceRef.trace_id,
            rootSpanId: traceRef.root_span_id,
          });
        } catch (error) {
          traceAvailable = false;
          await seedIssue(
            rec,
            "SDK trace export (continuing without further traces)",
            error,
          );
        }
      }
      items.push({
        ...planned,
        receipt_key: `${stem}:${lane}:${i}`,
        status: "completed",
        output: { text: output },
        latency_ms: lane === 0 ? 85 : 40,
        cost: lane === 0 ? 0.002 : 0.001,
        ...traceRef,
        // ExternalRunScore has additionalProperties=false; only send its
        // metric/evaluator identifiers and assessment fields, not the metric
        // response's display name.
        score_refs: [
          {
            metric_id: metric.metric_id,
            evaluator_version_id: metric.evaluator_version_id,
            status: "assessed",
            value: regressed ? 0 : 1,
          },
        ],
      });
    }
    await actor.api.post(`${RUNS}${run}/results/`, { items });
    rec.save();
  }
  pair.runs = ids;
}

// leaderboardModel.js compareUrl and ExperimentBar.jsx: the Compare strip
// routes Data, Matrix, Paths and Summary, carrying the selection in the URL.
const TABS = ["Data", "Matrix", "Paths", "Summary"] as const;
const tab = (page: Page, name: (typeof TABS)[number]) =>
  page.getByRole("tab", { name, exact: true });
const grid = (page: Page) => page.getByRole("grid", { name: "Rows by runs" });

async function openCompare(w: Walk, pair: Pair, view: "data" | "matrix") {
  const { dataset, runs } = pair;
  const params = runs
    ? new URLSearchParams({
        runs: runs.join(","),
        baseline: runs[0],
        cand: runs[1],
      })
    : "";
  await w.page.goto(
    dataset
      ? `/dashboard/develop/${dataset}/compare/${view}?${params}`
      : "/dashboard/develop",
    {
      waitUntil: "domcontentloaded",
      timeout: READY,
    },
  );
  if (!dataset) {
    w.note(
      "Seeded dataset unavailable; captured the Develop entry instead of Compare runs.",
    );
    return false;
  }
  if (!runs)
    w.note(
      "The SDK pair did not finish seeding; Compare was opened without it.",
    );
  return w.wait(
    w.page.getByText("Compare runs", { exact: true }),
    "Compare runs heading",
    READY,
  );
}

async function matrixReady(w: Walk) {
  const matrix = grid(w.page);
  if (await w.wait(matrix, "Matrix grid", READY)) return true;
  const refusal = w.page.getByText(
    /Pick at least 2 runs|Pick runs to compare|can.t be lined up|Couldn.t load the matrix/i,
  );
  if (await refusal.first().isVisible())
    w.note(`Matrix refusal: ${await refusal.first().innerText()}`);
  return false;
}

async function noteHidden(w: Walk, target: Locator, label: string) {
  try {
    await target.first().waitFor({ state: "hidden", timeout: 2_000 });
    w.reach(label);
    return true;
  } catch {
    w.note(`${label}: surface remained visible`);
    return false;
  }
}

async function keyboardClose(
  w: Walk,
  surface: Locator,
  control: Locator,
  label: string,
) {
  // Focus the panel's own button rather than leaving focus on the grid or
  // in a search field, where Escape can be consumed by a different surface.
  await control.first().focus({ timeout: 5_000 });
  await w.page.keyboard.press("Escape");
  await w.shot("first-escape");
  if (await surface.isVisible()) await w.page.keyboard.press("Escape");
  if (!(await noteHidden(w, surface, `${label} closed by Escape`))) {
    await control.first().press("Enter", { timeout: 5_000 });
    await noteHidden(
      w,
      surface,
      `${label} closed with Enter on its return control`,
    );
  }
  await w.shot("after-keyboard-close");
}

async function noteStrip(w: Walk) {
  const strip = w.page
    .getByRole("tablist")
    .filter({ has: tab(w.page, "Matrix") });
  const facts = await strip.getByRole("tab").evaluateAll((tabs) =>
    tabs.map((el) => {
      const { left, right, top, bottom, width, height } =
        el.getBoundingClientRect();
      const x = (left + right) / 2;
      const y = (top + bottom) / 2;
      return {
        label: el.textContent?.trim(),
        selected: el.getAttribute("aria-selected"),
        box: [left, top, width, height].map(Math.round),
        centerHittable: el.contains(document.elementFromPoint(x, y)),
      };
    }),
  );
  w.note(`Compare tabs (viewport x/y/w/h, hit test): ${JSON.stringify(facts)}`);
  for (const name of TABS)
    if (!facts.some((entry) => entry.label === name))
      w.note(`${name} tab missing from strip`);
}

test(
  "PREWALK-E2E-001: record Compare Matrix, Paths and keyboard recovery",
  {
    tag: ["@flow", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "PREWALK-E2E-001",
      area: "ome146-pre",
      userGoal:
        "Inspect two scored runs in Compare and return to the Matrix after drilling into a row.",
      steps: [
        "open Compare Data and inspect its four-tab strip",
        "select Matrix",
        "open Paths and switch its view",
        "open a Matrix cell and press Escape",
        "open a row drawer and press Escape",
        "filter to Flaky and recover with Show all",
        "open Why → Explain if offered and dismiss it",
      ],
      browserChecks: [
        "Record-only screenshots and facts; missing controls and refusals are observations, not failures.",
      ],
    }),
  },
  async ({ actor, context, request: collector }, info) => {
    test.setTimeout(1_200_000);
    const rec = areaRecorder("matrix", process.env.E2E_ARM ?? "base");
    const pair: Pair = {};
    try {
      await seedSdkMatrix(
        actor,
        collector,
        rec,
        pair,
        `e2e-pre-matrix-${info.workerIndex}-${Date.now().toString(36)}`,
      );
    } catch (error) {
      await seedIssue(rec, "SDK Matrix pair", error);
    }
    // Collector acceptance is not a trace join. Let Paths and Side by side see
    // indexed spans before walking, without making missing traces a test failure.
    try {
      if (
        pair.runs &&
        Array.isArray(rec.seeds.traces) &&
        rec.seeds.traces.length === 4
      ) {
        const runs = pair.runs;
        await expect
          .poll(async () => {
            const pages = await Promise.all(
              runs.map((run) =>
                actor.api.get<Envelope<{ traces: unknown[] }>>(
                  `${RUNS}${run}/traces/`,
                ),
              ),
            );
            return pages.map(({ result }) => result.traces.length);
          }, POLL.SPAN_VISIBLE)
          .toEqual([2, 2]);
      }
    } catch (error) {
      await seedIssue(rec, "SDK trace join not confirmed", error);
    }
    rec.save();
    await info.attach("matrix-seed", {
      body: JSON.stringify({ seeds: rec.seeds, issues: rec.issues }),
      contentType: "application/json",
    });

    for (const viewport of WALK_VIEWPORTS) {
      await walkStep(context, rec, "01-compare-tabs", viewport, async (w) => {
        if (await openCompare(w, pair, "data")) {
          await w.wait(tab(w.page, "Data"), "Compare tabs visible", READY);
          if (pair.runs)
            await w.wait(
              w.page.getByTestId("results-toolbar"),
              "Compare Data toolbar",
              READY,
            );
          await noteStrip(w);
        }
        await w.shot("compare-landing");
      });

      await walkStep(context, rec, "02-matrix-tab", viewport, async (w) => {
        if (
          (await openCompare(w, pair, "data")) &&
          (await w.click(tab(w.page, "Matrix"), "Matrix tab"))
        ) {
          await matrixReady(w);
          await noteStrip(w);
          const labels = await grid(w.page)
            .getByRole("gridcell")
            .evaluateAll((cells) =>
              cells.map((el) => el.getAttribute("aria-label")).filter(Boolean),
            );
          w.note(`Matrix cell labels: ${JSON.stringify(labels)}`);
        }
        await w.shot("matrix");
      });

      await walkStep(context, rec, "03-paths-switch", viewport, async (w) => {
        if (
          !(await openCompare(w, pair, "matrix")) ||
          !(await w.click(tab(w.page, "Paths"), "Paths tab"))
        ) {
          await w.shot("paths-not-reached");
          return;
        }
        const { page } = w;
        await w.wait(
          page
            .getByTestId("paths-table")
            .or(page.getByTestId("paths-graph"))
            .or(page.getByTestId("paths-overlay"))
            .or(page.getByTestId("paths-not-in-release"))
            .or(
              page.getByText(
                /has no paths|no runs to show paths|couldn.t load.*paths/i,
              ),
            ),
          "Paths content or empty/error state",
          READY,
        );
        const switcher = page.getByRole("group", { name: "Paths view" });
        const table = switcher.getByRole("button", {
          name: "Table",
          exact: true,
        });
        const graph = switcher.getByRole("button", {
          name: "Graph",
          exact: true,
        });
        const held = page.getByTestId("paths-not-in-release");
        if (await held.isVisible())
          w.note(
            "Paths data is not available in this release; recording the view switch only.",
          );
        await w.shot("paths-landing");
        const toGraph =
          (await table
            .getAttribute("aria-pressed", { timeout: 3_000 })
            .catch(() => null)) === "true";
        const next = toGraph ? graph : table;
        const label = toGraph ? "Graph" : "Table";
        if (await w.click(next, `Paths ${label} view`)) {
          await w.wait(
            next.and(page.locator('[aria-pressed="true"]')),
            `Paths ${label} selected`,
            5_000,
          );
          await w.shot("paths-switched");
        }
        if (await w.click(tab(page, "Matrix"), "Return to Matrix tab")) {
          await matrixReady(w);
          await w.shot("matrix-return");
        }
      });

      await walkStep(
        context,
        rec,
        "04-cell-side-by-side",
        viewport,
        async (w) => {
          await openCompare(w, pair, "matrix");
          await matrixReady(w);
          // Click the score inside MatrixCell. Its TraceChip container stops
          // propagation and can occupy the center of the desktop gridcell.
          const score = grid(w.page)
            .getByRole("gridcell", { name: /\b0 of 1 trials passed$/ })
            .getByText("0/1", { exact: true });
          if (!(await w.click(score, "Scored Matrix cell"))) {
            await w.shot("cell-not-reached");
            return;
          }
          const workspace = w.page.getByTestId("task-compare");
          if (!(await w.wait(workspace, "Side by side workspace", READY))) {
            await w.shot("workspace-not-reached");
            return;
          }
          await w.wait(
            workspace.getByTestId("tc-toolbar"),
            "Steps toolbar",
            READY,
          );
          await w.shot("side-by-side");
          await keyboardClose(
            w,
            workspace,
            workspace.getByRole("button", { name: "Matrix", exact: true }),
            "Side by side",
          );
          if (!(await workspace.isVisible())) await matrixReady(w);
        },
      );

      await walkStep(context, rec, "05-row-drawer", viewport, async (w) => {
        await openCompare(w, pair, "matrix");
        await matrixReady(w);
        if (
          !(await w.click(
            grid(w.page).getByRole("rowheader"),
            "Matrix row header",
          ))
        ) {
          await w.shot("row-not-reached");
          return;
        }
        const drawer = w.page.getByTestId("result-drawer-overlay");
        if (await w.wait(drawer, "Result drawer", READY)) {
          await drawer
            .getByText("Loading row…", { exact: true })
            .waitFor({ state: "hidden", timeout: READY })
            .catch(() => w.note("Row was still loading at capture"));
          await w.shot("drawer-open");
          const back = drawer.getByRole("button", { name: "Back to rows" });
          const close = drawer.getByRole("button", {
            name: "Close",
            exact: true,
          });
          await keyboardClose(
            w,
            drawer,
            (await back.isVisible()) ? back : close,
            "Result drawer",
          );
        } else {
          await w.shot("drawer-not-reached");
        }
      });

      await walkStep(
        context,
        rec,
        "06-empty-filter-recovery",
        viewport,
        async (w) => {
          await openCompare(w, pair, "matrix");
          await matrixReady(w);
          const flaky = w.page
            .getByRole("group", { name: "Show rows" })
            .getByRole("button", { name: /^Flaky\b/i });
          if (await w.click(flaky, "Flaky filter")) {
            await w.wait(
              w.page.getByText(/^No rows match/),
              "No matching rows (one trial per row)",
            );
            await w.shot("filtered-empty");
            if (
              await w.click(
                w.page.getByRole("button", { name: /^Show all \d+$/ }),
                "Show all rows",
              )
            ) {
              await w.wait(grid(w.page), "Rows restored");
              await w.shot("all-rows-restored");
            }
          } else {
            await w.shot("filter-not-reached");
          }
        },
      );

      await walkStep(context, rec, "07-why-explain", viewport, async (w) => {
        await openCompare(w, pair, "matrix");
        await matrixReady(w);
        if (
          !(await w.click(
            w.page.getByRole("button", { name: /^Why: open the worst/i }),
            "Matrix Why menu",
          ))
        ) {
          await w.shot("why-not-offered");
          return;
        }
        await w.shot("why-menu");
        if (
          await w.click(
            w.page.getByRole("menuitem", { name: /^Explain\b/ }),
            "Explain option",
          )
        ) {
          const panel = w.page.getByTestId("matrix-why-panel");
          if (await w.wait(panel, "Root-causes explanation")) {
            const text = await panel
              .innerText({ timeout: 3_000 })
              .catch(() => "");
            w.note(
              `Explanation shown: ${text.replace(/\s+/g, " ").slice(0, 300)}`,
            );
            await w.shot("explanation");
            await w.page.keyboard.press("Escape");
            await noteHidden(w, panel, "Explanation dismissed by Escape");
            await w.shot("explanation-dismissed");
          } else await w.shot("explanation-not-reached");
        }
      });
    }
  },
);
