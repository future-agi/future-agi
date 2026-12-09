import { createHash, randomBytes, randomUUID } from "node:crypto";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as pause } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import {
  request,
  type BrowserContext,
  type Locator,
  type Page,
  type Request,
} from "@playwright/test";
import { ApiError } from "../../lib/api-client";
import { E2E } from "../../lib/env";
import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { sendTrace } from "../../lib/otlp";
import type { TestActor } from "../../lib/provisioning";
import { POLL, type StateProbe } from "../../lib/state-probe";
import { MockUpstream } from "../../lib/upstream";
import {
  EXPERIMENTS,
  nativeState,
  seedPairwise,
} from "./pairwise-judge-fixture";

// Record-only UI flow. A missing product surface, failed click, offscreen target,
// or refusal belongs in facts.json; it must not mask the remaining browser arms.
// Seed transports are real; the existing exec seed uses the stack-local model.
const OUT = fileURLToPath(
  new URL("../../../docs/ux/ome146-finish-b/", import.meta.url),
);
const RUNS = "/model-hub/experiment-runs/";
const TEMPLATES = "/model-hub/eval-templates/create-v2/";
const ALERTS = "/dashboard/alerts";
const NOTE =
  "This comparison uses the baseline selected for this view. Evaluation movement is unavailable because the dataset has no pinned baseline.";
const CLASSIC = [
  "Classic experiments show saved answers only. Analysis and Matrix need run records. Classic experiments have no Production traces.",
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.",
  "Some Classic answers aren't available for this task. Classic experiments have no Production traces.",
  "Classic experiments can't be shown as lanes, so they're left out of this comparison.",
];
const VIEWPORTS = [
  { width: 1440, height: 900, theme: "light" },
  { width: 390, height: 844, theme: "light" },
  { width: 360, height: 780, theme: "light" },
  { width: 1440, height: 900, theme: "dark" },
  { width: 768, height: 1024, theme: "light" },
] as const;
const SHORT = { width: 390, height: 600, theme: "light" } as const;
type Viewport = (typeof VIEWPORTS)[number] | typeof SHORT;
type Envelope<T> = { result: T };
type RunPair = {
  dataset: string;
  runs: [string, string, ...string[]];
  row: string;
  example: string;
};
type AlertSeed = {
  project: string;
  projectName: string;
  alertName?: string;
  traceId?: string;
};
type Read = {
  method: string;
  path: string;
  params: Record<string, string>;
  status?: number;
  failed?: true;
};
const datasetPath = (id: string, suffix: string) =>
  `/model-hub/datasets/${id}/${suffix}/`;
const experimentLink = (experiment: string, pair: RunPair) =>
  `/dashboard/develop/experiment/${experiment}/data?${new URLSearchParams({ runs: pair.runs.join(","), baseline: pair.runs[0], cand: pair.runs[1] })}`;
const compareLink = (pair: RunPair, tab: "data" | "summary" | "tasks") =>
  `/dashboard/develop/${pair.dataset}/compare/${tab}?${new URLSearchParams({
    runs: pair.runs.join(","),
    baseline: pair.runs[0],
    cand: pair.runs[1],
    ...(tab === "tasks" ? { row: pair.example, rail: "all" } : {}),
  })}`;
const problem = (error: unknown) =>
  error instanceof ApiError
    ? `HTTP ${error.status} ${error.path}`
    : error instanceof Error
      ? error.message.split("\n")[0].slice(0, 220)
      : "Unknown failure";

async function endpoint(
  actor: TestActor,
  path: string,
  query: Record<string, string> = {},
) {
  try {
    return {
      path,
      query,
      status: 200,
      result: (await actor.api.get<Envelope<unknown>>(path, query)).result,
    };
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    const body = error.body as { detail?: unknown; result?: unknown } | null;
    const message = body?.detail ?? body?.result;
    return {
      path,
      query,
      status: error.status,
      ...(typeof message === "string" ? { message } : {}),
    };
  }
}

function traceCredentials(actor: TestActor) {
  if (!actor.apiKey || !actor.secretKey)
    throw new Error("Provisioning did not return both collector credentials");
  // The collector accepts documented Basic auth as well as the SDK's key
  // headers. Supply both through the local-only transport; never log either.
  return {
    apiKey: actor.apiKey,
    secretKey: actor.secretKey,
    headers: {
      Authorization: `Basic ${Buffer.from(`${actor.apiKey}:${actor.secretKey}`).toString("base64")}`,
    },
  };
}

async function seedSdk(actor: TestActor, prefix: string, issues: string[]) {
  // Public dataset-version and SDK recording endpoints; follows
  // dsx-walks/dataset.sdkRunTraces.spec.ts. Real joined OTLP steps for each lane.
  const {
    result: { dataset_id: dataset },
  } = await actor.api.post<Envelope<{ dataset_id: string }>>(
    "/model-hub/develops/create-dataset-manually/",
    {
      dataset_name: `${prefix} — A long comparative dataset name for the narrow header`,
      model_type: "GenerativeLLM",
      number_of_rows: 2,
      number_of_columns: 1,
    },
  );
  const table = await actor.api.get<
    Envelope<{ table: { row_id: string }[]; column_config: { id: string }[] }>
  >(`/model-hub/develops/${dataset}/get-dataset-table/`, {
    page_size: 25,
    current_page_index: 0,
  });
  if (table.result.table.length !== 2)
    throw new Error("Expected two seeded dataset rows");
  const col = table.result.column_config[0].id;
  const inputs = table.result.table.map(({ row_id }) => ({
    row: row_id,
    example: randomUUID(),
  }));
  for (const [i, item] of inputs.entries()) {
    await actor.api.post(`/model-hub/develops/${dataset}/update_cell_value/`, {
      row_id: item.row,
      column_id: col,
      new_value: `Invoice instructions · task ${i + 1}`,
    });
  }
  const version = (
    await actor.api.post<Envelope<{ id: string }>>(
      datasetPath(dataset, "versions"),
      {
        description: "Narrow comparison UI evidence",
        items: inputs.map(({ row, example }, i) => ({
          example_id: example,
          legacy_row_id: row,
          input: { question: `Invoice instructions · task ${i + 1}` },
          expected: { answer: "Confirm the invoice and send the reply." },
        })),
      },
    )
  ).result.id;
  const runs: [string, string] = [randomUUID(), randomUUID()];
  const { result: metric } = await actor.api.post<
    Envelope<{ metric_id: string; evaluator_version_id: string }>
  >(datasetPath(dataset, "external-metrics"), {
    name: "Invoice review completeness",
    output_type: "numeric",
    higher_is_better: true,
    source_hash: createHash("sha256")
      .update(`${prefix}-invoice-review`)
      .digest("hex"),
  });
  const traceReceipts: {
    run: string;
    example: string;
    traceId: string;
    spanIds: string[];
  }[] = [];
  const collector = await request.newContext();
  let canSeedTraces = true;
  try {
    for (const [lane, run] of runs.entries()) {
      await actor.api.post(RUNS, {
        run_id: run,
        dataset_version_id: version,
        expected_items: inputs.map(({ example }) => ({
          example_id: example,
          trial_number: 1,
        })),
        evaluator_metric_ids: [metric.metric_id],
        metadata: {
          name: "Same human SDK run name with a distinguishing run number",
        },
      });
      const items = [];
      for (const [idx, { example }] of inputs.entries()) {
        const output =
          lane === 0
            ? "Invoice total confirmed."
            : "Invoice remains unconfirmed.";
        const rootSpanId = randomBytes(8).toString("hex");
        const startTimeUnixNano = BigInt(Date.now()) * 1_000_000n;
        let trace: Awaited<ReturnType<typeof sendTrace>> | undefined;
        if (canSeedTraces) {
          try {
            trace = await sendTrace(collector, {
              rootSpanId,
              startTimeUnixNano,
              endTimeUnixNano: startTimeUnixNano + 600_000_000n,
              collectorUrl: E2E.collectorUrl,
              ...traceCredentials(actor),
              projectName: `${prefix}-recorded-steps`,
              resourceAttributes: { project_type: "observe" },
              rootName: `Review invoice ${idx + 1}`,
              childName:
                lane === 0 ? "Confirm invoice" : "Escalate missing invoice",
              rootAttributes: {
                "fi.experiment.run_id": run,
                "fi.experiment.example_id": example,
                "input.value": "Look up the invoice.",
                "output.value": output,
              },
              childAttributes: {
                "input.value": "Invoice reference",
                "output.value": output,
              },
              additionalSpans: [
                "Read account references",
                "Verify mailing address in the local invoice fixture",
                "Check prior invoice details and timestamps",
                "Record why the invoice was confirmed or escalated",
              ].map((name, i) => ({
                spanId: randomBytes(8).toString("hex"),
                parentSpanId: rootSpanId,
                name,
                startTimeUnixNano:
                  startTimeUnixNano + BigInt(i + 1) * 100_000_000n,
                endTimeUnixNano:
                  startTimeUnixNano + BigInt(i + 2) * 100_000_000n,
                attributes: {
                  "fi.span.kind": "tool",
                  "input.value": "Invoice reference",
                  "output.value":
                    i === 0 && lane > 0 ? "Needs review" : "Checked",
                },
              })),
            });
          } catch (error) {
            canSeedTraces = false;
            issues.push(`SDK recorded steps NOT REACHED: ${problem(error)}`);
          }
        }
        if (trace)
          traceReceipts.push({
            run,
            example,
            traceId: trace.traceId,
            spanIds: trace.spanIds,
          });
        items.push({
          example_id: example,
          trial_number: 1,
          receipt_key: `${prefix}:${lane}:${idx}`,
          status: "completed",
          output,
          ...(trace
            ? { trace_id: trace.traceId, root_span_id: trace.spanIds[0] }
            : {}),
          score_refs: [
            {
              metric_id: metric.metric_id,
              evaluator_version_id: metric.evaluator_version_id,
              status: "assessed",
              value: lane === 0 ? 0.9 : 0.25,
            },
          ],
        });
      }
      await actor.api.post(`${RUNS}${run}/results/`, { items });
    }
  } finally {
    await collector.dispose();
  }
  const pair: RunPair = { dataset, runs, ...inputs[0] };
  return { pair, col, version, traceReceipts, metric };
}

async function seedClassic(
  actor: TestActor,
  native: RunPair,
  col: string,
  prefix: string,
) {
  // Same Classic TTS path as EXP-E2E-014. Terminal Classic experiment IDs
  // remain legacy IDs; no fabricated canonical run and no storage writes.
  const mock = new MockUpstream();
  const model = `${prefix}-classic-model`;
  await mock.registerReplyRules(model, [
    {
      user_contains: "Read the invoice instructions.",
      body: "Saved invoice instructions",
    },
  ]);
  await actor.api.post("/model-hub/custom_models/create/", {
    model_provider: "openai",
    model_name: model,
    input_token_cost: 0,
    output_token_cost: 0,
    config_json: {
      key: "ome146-local-fixture-only",
      api_base: `${mock.baseUrl(model)}/v1`,
    },
  });
  const {
    result: { id: template },
  } = await actor.api.post<Envelope<{ id: string }>>(TEMPLATES, {
    name: `${prefix}-classic-eval`,
    eval_type: "code",
    code_language: "python",
    output_type: "pass_fail",
    code: "def evaluate(output, **kwargs):\n    return bool(output)\n",
    pass_threshold: 0.5,
    check_internet: false,
    error_localizer_enabled: false,
  });
  const ids = await Promise.all(
    ["base", "candidate"].map(async (variant) => {
      const name = `Classic · Invoice instructions (${variant}) ${prefix}`;
      const made = await actor.api.post<Envelope<string>>(EXPERIMENTS, {
        name,
        dataset_id: native.dataset,
        column_id: col,
        experiment_type: "tts",
        prompt_config: [
          {
            name,
            model,
            messages: [
              {
                role: "user",
                content: [
                  { type: "text", text: "Read the invoice instructions." },
                ],
              },
            ],
          },
        ],
        user_eval_metrics: [
          { template_id: template, name, config: { mapping: { output: col } } },
        ],
      });
      const id = /experiment_id=([\da-f-]{36})/i.exec(made.result)?.[1];
      if (!id)
        throw new Error("Classic submit did not return an experiment ID");
      return id;
    }),
  );
  await expect
    .poll(
      async () => {
        const details = await Promise.all(
          ids.map((id) =>
            actor.api.get<
              Envelope<{
                status: string;
                opens_in_full_results: boolean;
                runs?: unknown[];
              }>
            >(`${EXPERIMENTS}${id}/`),
          ),
        );
        return details.every(
          ({ result }) =>
            /^(Completed|Failed|Error|Cancelled)$/i.test(result.status) &&
            !result.opens_in_full_results &&
            !result.runs?.length,
        );
      },
      {
        ...POLL.ASYNC_JOB,
        message: "Two terminal Classic experiments without canonical runs",
      },
    )
    .toBe(true);
  const [a, b] = ids.map((id) => `legacy:${id}`);
  const terminal = await Promise.all(
    ids.map(async (id) => ({
      id,
      status: (
        await actor.api.get<Envelope<{ status: string }>>(
          `${EXPERIMENTS}${id}/`,
        )
      ).result.status,
    })),
  );
  return {
    terminal,
    classic: { ...native, runs: [a, b] as [string, string] },
    mixed: { ...native, runs: [a, native.runs[0]] as [string, string] },
  };
}

async function seedExec(
  actor: TestActor,
  probe: StateProbe,
  prefix: string,
  info: Parameters<typeof seedPairwise>[4],
) {
  const seeded = await seedPairwise(
    actor,
    probe,
    new MockUpstream(),
    prefix,
    info,
  );
  await expect
    .poll(
      async () => {
        const state = await nativeState(probe, actor, seeded.experimentId);
        return (
          state.runs.length === 2 &&
          state.runs.every((run) => run.status === "completed") &&
          state.items.length >= 4 &&
          state.items.every((item) => item.status === "completed")
        );
      },
      {
        ...POLL.EVAL_RESULT,
        timeout: 150_000,
        message: "Two completed execution runs and their recorded items",
      },
    )
    .toBe(true);
  const state = await nativeState(probe, actor, seeded.experimentId);
  const [a, b] = seeded.prompts.map(
    (prompt) =>
      state.runs.find((run) => run.prompt_version_id === prompt.versionId)!,
  );
  const example = state.items.find((item) => item.run_id === a.id)!;
  return {
    experiment: seeded.experimentId,
    pair: {
      dataset: seeded.datasetId,
      runs: [a.id, b.id],
      row: seeded.rowIds[0],
      example: example.example_id,
    } as RunPair,
  };
}

async function seedAlerts(
  actor: TestActor,
  prefix: string,
  issues: string[],
): Promise<AlertSeed> {
  const projectName = `${prefix}-monitored-project`;
  const {
    result: { project_id: project },
  } = await actor.api.post<Envelope<{ project_id: string }>>(
    "/tracer/project/",
    {
      name: projectName,
      trace_type: "observe",
      model_type: "GenerativeLLM",
    },
  );
  const seed: AlertSeed = { project, projectName };
  const collector = await request.newContext();
  try {
    const trace = await sendTrace(collector, {
      collectorUrl: E2E.collectorUrl,
      ...traceCredentials(actor),
      projectName,
      resourceAttributes: { project_type: "observe" },
      rootName: "Measure monitored response",
      childName: "Record a monitored span",
    });
    seed.traceId = trace.traceId;
  } catch (error) {
    issues.push(`Alerts chart trace: ${problem(error)}`);
  } finally {
    await collector.dispose();
  }
  try {
    // Use the actual “Span response time” Alert Type from the layout ledger.
    // This native monitor needs no evaluator (view-trace-scoping.spec.ts).
    const alertName = `${prefix}-response-monitor`;
    await actor.api.post("/tracer/user-alerts/", {
      name: alertName,
      project,
      metric_type: "span_response_time",
      threshold_type: "static",
      threshold_operator: "greater_than",
      critical_threshold_value: 1,
      alert_frequency: 60,
      auto_threshold_time_window: 10_080,
      notification_emails: ["oncall@example.com"],
      filters: { observation_type: ["llm"] },
    });
    seed.alertName = alertName;
  } catch (error) {
    issues.push(`Alerts list seed: ${problem(error)}`);
  }
  return seed;
}

function observeRequests(page: Page) {
  const byRequest = new Map<Request, Read>();
  const paths =
    /\/(results(?:\/analysis)?|runs|task-compare(?:\/review)?|ci-summary|[\w-]*alerts[\w-]*|[\w-]*graph[\w-]*|[\w-]*evaluations[\w-]*|eval-movement|[\w-]*metric[\w-]*)\//;
  const keys = [
    "runs",
    "run",
    "run_id",
    "baseline",
    "cand",
    "include",
    "row",
    "column_config_only",
  ];
  let last = Date.now();
  page.on("request", (req) => {
    const url = new URL(req.url());
    if (url.origin !== new URL(E2E.apiUrl).origin || !paths.test(url.pathname))
      return;
    byRequest.set(req, {
      method: req.method(),
      path: url.pathname,
      params: Object.fromEntries(
        [...url.searchParams].filter(([key]) => keys.includes(key)),
      ),
    });
    last = Date.now();
  });
  page.on("response", (res) => {
    const read = byRequest.get(res.request());
    if (read) {
      read.status = res.status();
      last = Date.now();
    }
  });
  page.on("requestfailed", (req) => {
    const read = byRequest.get(req);
    if (read) {
      read.failed = true;
      last = Date.now();
    }
  });
  const snapshot = () => [...byRequest.values()].map((read) => ({ ...read }));
  return {
    snapshot,
    async settle() {
      const start = Date.now();
      while (Date.now() - start < 6_000) {
        if (
          Date.now() - Math.max(start, last) > 1_700 &&
          snapshot().every((read) => read.status || read.failed)
        )
          return true;
        await pause(100);
      }
      return false;
    },
  };
}

async function observeDocument(page: Page, theme: string) {
  await page.addInitScript((mode) => {
    localStorage.setItem("settings", JSON.stringify({ themeMode: mode }));
    const selector = ".notistack-SnackbarContainer #notistack-snackbar";
    const messages: { text: string; atMs: number }[] = [];
    const seen = new WeakMap<Element, number>();
    Object.assign(window, { ome146FinishBToasts: messages });
    const scan = (node: Node | null) => {
      if (!(node instanceof Element)) return;
      for (const el of [
        ...(node.matches(selector) ? [node] : []),
        ...node.querySelectorAll(selector),
      ]) {
        const clone = el.cloneNode(true) as Element;
        clone
          .querySelectorAll('button, [role="button"]')
          .forEach((button) => button.remove());
        const text = clone.textContent?.replace(/\s+/g, " ").trim();
        if (!text) continue;
        const prior = seen.get(el);
        if (prior === undefined) {
          seen.set(el, messages.length);
          messages.push({ text, atMs: Math.round(performance.now()) });
        } else messages[prior].text = text;
      }
    };
    new MutationObserver((records) => {
      scan(document.documentElement);
      for (const record of records)
        for (const node of record.addedNodes) scan(node);
    }).observe(document, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  }, theme);
}

type Query = {
  selector: string;
  exact?: string;
  pattern?: string;
  last?: boolean;
  scope?: string;
  shadows?: boolean;
};
type Targets = Record<string, Query>;
const controls =
  'button, a, input, [role="button"], [role="menuitem"], [role="tab"], [role="combobox"], [role="slider"]';
const byText = (exact: string, selector = controls): Query => ({
  selector,
  exact,
});
const byAttr = (selector: string): Query => ({ selector });

async function collect(page: Page, targets: Targets) {
  return page.evaluate(
    ({ targets, exactCopy, note }) => {
      const trim = (value: string | null | undefined) =>
        (value ?? "").replace(/\s+/g, " ").trim();
      const text = (el: Element) =>
        trim((el as HTMLElement).innerText ?? el.textContent);
      const name = (el: Element) =>
        trim(el.getAttribute("aria-label")) ||
        text(el) ||
        trim(el.getAttribute("title")) ||
        trim(el.getAttribute("placeholder"));
      const visible = (el: Element) => {
        const css = getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return (
          rect.width > 0 &&
          rect.height > 0 &&
          css.visibility === "visible" &&
          css.display !== "none"
        );
      };
      const descendants = (
        selector: string,
        scope?: Element | null,
        shadows?: boolean,
      ) => {
        const root = scope ?? document;
        const nodes = [...root.querySelectorAll(selector)];
        if (shadows) {
          const walk = (parent: Document | Element | ShadowRoot) => {
            for (const el of parent.querySelectorAll("*")) {
              if (!el.shadowRoot) continue;
              nodes.push(...el.shadowRoot.querySelectorAll(selector));
              walk(el.shadowRoot);
            }
          };
          walk(root);
        }
        return nodes.filter(visible);
      };
      const parentOf = (node: Element) => {
        const root = node.getRootNode();
        return (
          node.parentElement ?? (root instanceof ShadowRoot ? root.host : null)
        );
      };
      const describe = (el: Element | null) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const css = getComputedStyle(el);
        const cx = r.left + r.width / 2,
          cy = r.top + r.height / 2;
        const hit = (x: number, y: number) => {
          let target = document.elementFromPoint(x, y);
          while (target?.shadowRoot) {
            const nested = target.shadowRoot.elementFromPoint(x, y);
            if (!nested || nested === target) break;
            target = nested;
          }
          let self = false;
          for (let host = target; host; host = parentOf(host)) {
            if (host === el) {
              self = true;
              break;
            }
          }
          return {
            self,
            target: target
              ? `${target.tagName} ${name(target).slice(0, 90)}`.trim()
              : null,
          };
        };
        const clipX: { tag: string; left: number; right: number }[] = [];
        for (let host = parentOf(el); host; host = parentOf(host)) {
          if (!/auto|scroll|hidden|clip/.test(getComputedStyle(host).overflowX))
            continue;
          const box = host.getBoundingClientRect();
          if (r.left < box.left - 0.5 || r.right > box.right + 0.5) {
            clipX.push({ tag: host.tagName, left: box.left, right: box.right });
          }
        }
        return {
          tag: el.tagName,
          name: name(el).slice(0, 280),
          text: text(el).slice(0, 480),
          left: r.left,
          right: r.right,
          top: r.top,
          bottom: r.bottom,
          width: r.width,
          height: r.height,
          withinViewport:
            r.width > 0 &&
            r.height > 0 &&
            r.left >= -0.5 &&
            r.right <= innerWidth + 0.5 &&
            r.top >= -0.5 &&
            r.bottom <= innerHeight + 0.5,
          centre: hit(cx, cy),
          trailingEdge: hit(r.right - Math.min(3, r.width / 2), cy),
          clipX,
          clientWidth: el.clientWidth,
          scrollWidth: el.scrollWidth,
          clientHeight: el.clientHeight,
          scrollHeight: el.scrollHeight,
          scrollTop: el.scrollTop,
          scrollLeft: el.scrollLeft,
          overflowX: css.overflowX,
          overflowY: css.overflowY,
          textOverflow: css.textOverflow,
          whiteSpace: css.whiteSpace,
          value:
            el instanceof HTMLInputElement
              ? el.value
              : el.getAttribute("aria-valuenow"),
          tabIndex: (el as HTMLElement).tabIndex,
          expanded: el.getAttribute("aria-expanded"),
          focusVisible: el.matches(":focus-visible"),
          disabled: el.matches(':disabled, [aria-disabled="true"]'),
        };
      };
      const selected = Object.fromEntries(
        Object.entries(targets).map(([key, query]) => {
          const scope = query.scope
            ? document.querySelector(query.scope)
            : null;
          const matches =
            query.scope && !scope
              ? []
              : descendants(query.selector, scope, query.shadows).filter(
                  (el) =>
                    (query.exact === undefined ||
                      name(el) === query.exact ||
                      text(el) === query.exact) &&
                    (!query.pattern ||
                      new RegExp(query.pattern, "i").test(name(el))),
                );
          return [
            key,
            (query.last ? matches.slice(-1) : matches.slice(0, 24)).map(
              describe,
            ),
          ];
        }),
      );
      const main = document.querySelector("main") ?? document.body;
      const scroller = document.scrollingElement ?? document.documentElement;
      const toastLog = (
        window as unknown as {
          ome146FinishBToasts?: { text: string; atMs: number }[];
        }
      ).ome146FinishBToasts;
      const uniqueTextCount = (phrase: string) =>
        [...document.querySelectorAll("body *")].filter(
          (el) =>
            visible(el) &&
            text(el) === phrase &&
            ![...el.children].some(
              (child) => visible(child) && text(child) === phrase,
            ),
        ).length;
      return {
        route: `${location.pathname}${location.search}`,
        theme: document.documentElement.dataset.theme,
        viewport: { width: innerWidth, height: innerHeight },
        page: {
          clientWidth: scroller.clientWidth,
          scrollWidth: scroller.scrollWidth,
          documentScrollLeft: scroller.scrollLeft,
        },
        focus: describe(document.activeElement),
        targets: selected,
        toastHistory: [...(toastLog ?? [])],
        toastRects: descendants(
          '.notistack-SnackbarContainer [role="alert"]',
        ).map(describe),
        exactClassicCounts: Object.fromEntries(
          exactCopy.map((copy) => [copy, uniqueTextCount(copy)]),
        ),
        exactEvaluationNoteCount: uniqueTextCount(note),
        alertAndStatus: descendants('[role="alert"], [role="status"]')
          .map(describe)
          .slice(0, 16),
        bodyText: (document.body.innerText ?? "").slice(0, 7_000),
        headings: descendants('h1,h2,h3,h4,[role="heading"]', main).map(text),
      };
    },
    { targets, exactCopy: CLASSIC, note: NOTE },
  );
}

const common: Targets = {
  back: byText("Back"),
  compareTitle: byText(
    "Compare runs",
    'h1,h2,h3,h4,h5,[role="heading"],p,span',
  ),
  tabStrip: byAttr('[role="tablist"]'),
  tabs: byAttr('[role="tab"]'),
};
const laneTargets: Targets = {
  lanesTrigger: byText("Lanes"),
  pickerPaper: byAttr(".MuiPopover-paper:has([data-lane-picker])"),
  pickerScroller: byAttr("[data-lane-picker]"),
  sort: { selector: '[role="combobox"], input, select', pattern: "sort lanes" },
  trialButtons: { selector: "button", pattern: "^Trials of " },
  lastTrialButton: { selector: "button", pattern: "^Trials of ", last: true },
  lastLaneCheckbox: {
    selector: '[role="checkbox"], input[type="checkbox"]',
    scope: "[data-lane-picker]",
    last: true,
  },
};
const compareTargets: Targets = {
  ...common,
  ...laneTargets,
  datasetLink: {
    selector: "a",
    pattern: "comparative dataset|summary-selector",
  },
  headerPair: {
    selector: 'button,[role="combobox"]',
    pattern: "\\(#\\d+\\)|^Baseline|^Candidate",
  },
  summaryPickers: byAttr(
    'section[aria-label="Runs compared"] [role="combobox"], [aria-label="Analysis baseline"], [aria-label="Analysis candidate"]',
  ),
  summaryOptions: { selector: '[role="option"]' },
  runNames: {
    selector:
      'th, [role="columnheader"], [role="cell"], td, section[aria-label="Runs compared"] button',
    pattern: "\\(#\\d+\\)|distinguishing run number",
  },
  resultsGrid: byAttr("[data-results-grid-root]"),
};
const taskTargets: Targets = {
  ...common,
  ...laneTargets,
  stepsAndView: {
    selector: controls,
    pattern: "^(Steps|Graph|Call|View options|View)$",
  },
  findLabel: byText("Find in steps", "label, span, p"),
  findControl: byAttr(
    '.MuiInputBase-root:has(input[placeholder*="steps" i]), .MuiInputBase-root:has(input[aria-label*="step" i]), label[for] + .MuiInputBase-root',
  ),
  search: byAttr(
    'input[placeholder*="steps" i], input[id*="step" i], input[aria-label*="step" i]',
  ),
  laneCounter: {
    selector: 'p,span,[role="status"]',
    pattern: "^Lane \\d+ of \\d+$",
  },
  prevLane: byText("Previous lane"),
  nextLane: byText("Next lane"),
  story: byAttr(
    '[data-testid="tc-summary-sentence"], [role="region"][aria-label="Full story"]',
  ),
  storyTrigger: {
    selector: controls,
    pattern: "^(Collapse story|Read full story)$",
  },
  taskListTrigger: {
    selector: controls,
    pattern: "^(Close task list|Show the task list|Tasks)$",
  },
  taskRows: byAttr("button[data-row-label]"),
  selectedTask: byAttr('button[data-row-label][aria-current="true"]'),
  spanPanel: byAttr('[data-testid="tc-span-panel"]'),
  spanActions: {
    selector: controls,
    pattern: "^Open span$|^Close span|^Back to Steps$",
  },
  taskList: byAttr(
    '[role="dialog"], aside, [role="region"][aria-label="Runs"]',
  ),
  expected: byText("Expected", "p,h2,h3,h4,span,summary,button"),
  verdict: {
    selector: "p,span,button",
    pattern:
      "^Saved result · not scored$|^Ran · not scored$|^No trace ·|^Passed ",
  },
  title: {
    selector: 'h1,h2,h3,h4,[role="heading"],button',
    pattern: "Invoice instructions|Side by side",
  },
  recordedSteps: {
    selector: "p,span,button",
    pattern: "^(Review invoice|Confirm invoice|Escalate missing invoice)",
  },
  noSteps: { selector: "p,span", pattern: "^No steps were recorded" },
  rate: { selector: controls, pattern: "^Rate($| )" },
};
const evaluationsTargets: Targets = {
  ...common,
  title: byText("All evaluations", 'h1,h2,h3,h4,h5,p,[role="heading"]'),
  titleRow: byAttr("[data-experiment-evaluations-header]"),
  paper: { selector: ".MuiDrawer-paper", pattern: "All evaluations" },
  close: byText("Close evaluations"),
  resultsMore: byAttr(
    '[data-action-bar="results"] [aria-label="More actions"]',
  ),
  menu: byAttr('[role="menu"], [data-menu-item="addEvaluations"]'),
  note: byText(NOTE, '[role="status"], p'),
  evalRunAndAdd: {
    selector: controls,
    pattern: "^(More actions|Add(?: evaluations)?|Run all|Run selected)",
  },
  clippedTargets: {
    selector: 'p,span,button,[role="tab"]',
    pattern: "Higher is better|What changed|^(Summary|.*row-eval)$",
  },
};
const alertListTargets: Targets = {
  columns: byAttr('th, [role="columnheader"]'),
  firstRow: byAttr(
    'tbody tr:first-child > td, [role="row"][aria-rowindex="2"] > [role="gridcell"], .MuiDataGrid-row:first-child [data-field]',
  ),
  selection: byAttr(
    'thead input[type="checkbox"], thead [role="checkbox"], tbody tr:first-child input[type="checkbox"], .MuiDataGrid-columnHeaderCheckbox input, .MuiDataGrid-row:first-child input[type="checkbox"]',
  ),
  overflowCue: {
    selector: 'p,span,[role="status"]',
    pattern: "^Scroll (sideways|horizontally) for more columns\\.$",
  },
  grid: byAttr('table, [role="grid"], .MuiTableContainer-root'),
};
const wizardTargets: Targets = {
  step2: byText("Set Alert Configuration"),
  drawer: { selector: ".MuiDrawer-paper", pattern: "(Create|Edit) Alerts" },
  scrollports: byAttr(
    ".MuiDrawer-paper, .MuiDrawer-paper [data-alert-step-scroll], .MuiDrawer-paper [data-alert-step-scrollport]",
  ),
  name: byAttr(
    'input[data-alert-field="name"], input[placeholder="Enter alert name"]',
  ),
  chartStrip: byAttr("[data-alert-chart-strip]"),
  range: {
    selector: controls,
    pattern: "^(Today|Yesterday|7D|30D|3M|6M|12M|Custom|Refresh)$",
  },
  toggle: byText("Toggle chart height"),
  grip: byAttr(
    '[aria-label="Chart height"], .alert-chart-wrapper button[aria-label="Toggle chart height"] + div',
  ),
  charts: byAttr(
    ".alert-chart-wrapper, .apexcharts-canvas, .apexcharts-xaxis, .apexcharts-xaxis-texts-g, .apexcharts-xaxis-label",
  ),
  footer: byAttr(".MuiDrawer-paper footer"),
  actions: {
    selector: controls,
    pattern: "^(Cancel|Create Alert|Back)$",
    scope: ".MuiDrawer-paper",
  },
  emails: byAttr(
    'input[name*="email" i], input[placeholder*="email" i], [data-alert-field="emails"], .MuiFormHelperText-root',
  ),
};

type Snapshot = Awaited<ReturnType<typeof collect>>;
type Case = {
  section: string;
  viewport: Viewport;
  input: string;
  reached: string[];
  observations: string[];
  snapshots: Record<string, Snapshot>;
  screenshots: string[];
  reads: Read[];
  traversal?: unknown[];
};
type Arm = {
  page: Page;
  facts: Case;
  click: (locator: Locator, label: string) => Promise<boolean>;
  wait: (locator: Locator, label: string, timeout?: number) => Promise<boolean>;
  capture: (
    name: string,
    targets: Targets,
    screenshot?: boolean,
  ) => Promise<Snapshot>;
};
const visible = (locator: Locator) => locator.filter({ visible: true }).first();
const button = (page: Page, name: string | RegExp) =>
  page.getByRole("button", { name, exact: typeof name === "string" });

async function recordCase(
  context: BrowserContext,
  out: string,
  section: string,
  viewport: Viewport,
  input: string,
  execute: (run: Arm) => Promise<void>,
) {
  const page = await context.newPage();
  const facts: Case = {
    section,
    viewport,
    input,
    reached: [],
    observations: [],
    snapshots: {},
    screenshots: [],
    reads: [],
  };
  const reads = observeRequests(page);
  const { width, height, theme } = viewport;
  const wait: Arm["wait"] = async (locator, label, timeout = 9_000) => {
    try {
      await visible(locator).waitFor({ state: "visible", timeout });
      facts.reached.push(label);
      return true;
    } catch {
      facts.observations.push(`${label}: no visible target in ${timeout} ms`);
      return false;
    }
  };
  const click: Arm["click"] = async (locator, label) => {
    try {
      await visible(locator).click({ timeout: 4_000 });
      facts.reached.push(label);
      return true;
    } catch {
      facts.observations.push(
        `${label}: target missing, disabled or not hittable`,
      );
      return false;
    }
  };
  const capture: Arm["capture"] = async (name, targets, screenshot = true) => {
    if (!(await reads.settle()))
      facts.observations.push(
        `${name}: tracked reads did not settle within 6 seconds`,
      );
    const snapshot = await collect(page, targets);
    facts.snapshots[name] = snapshot;
    if (screenshot) {
      const file = `${section}-${width}x${height}-${theme}-${name}.png`;
      try {
        await page.screenshot({
          path: join(out, file),
          animations: "disabled",
          timeout: 5_000,
        });
        facts.screenshots.push(file);
      } catch {
        facts.observations.push(`${name}: screenshot did not complete`);
      }
    }
    return snapshot;
  };
  try {
    await page.setViewportSize({ width, height });
    await observeDocument(page, theme);
    await page.goto(input, { waitUntil: "domcontentloaded", timeout: 45_000 });
    await execute({ page, facts, click, wait, capture });
  } catch (error) {
    facts.observations.push(problem(error));
  } finally {
    if (!facts.screenshots.length) {
      try {
        await capture("unreached", common);
      } catch {
        facts.observations.push("Browser document unavailable");
      }
    }
    facts.reads = reads.snapshot();
    await page.close();
  }
  return facts;
}

async function visitData({ page, click, wait, capture }: Arm) {
  await wait(
    page.getByText("Compare runs", { exact: true }),
    "Compare runs chrome",
    35_000,
  );
  await wait(
    page
      .locator("[data-results-grid-root] .ag-row")
      .or(page.getByRole("alert")),
    "Results row or refusal",
  );
  await capture("tabs", compareTargets);
  if (
    await click(
      page.getByRole("tab", { name: "Summary", exact: true }),
      "Data → Summary tab",
    )
  ) {
    await capture("after-summary-click", compareTargets, false);
    await page
      .goBack({ waitUntil: "domcontentloaded", timeout: 10_000 })
      .catch(() => undefined);
    await capture("after-browser-back", compareTargets, false);
  }
}

async function visitSummary({ page, click, wait, capture, facts }: Arm) {
  await wait(
    page.getByText("Compare runs", { exact: true }),
    "Compare runs chrome",
    35_000,
  );
  await wait(
    page
      .getByRole("region", { name: "Runs compared" })
      .or(page.getByTestId("summary-error")),
    "Summary analysis or refusal",
    15_000,
  );
  await capture("summary", compareTargets);
  const candidate = page
    .getByRole("combobox", { name: "Analysis candidate" })
    .or(page.getByLabel("Analysis candidate", { exact: true }));
  if (await visible(candidate).count()) {
    await visible(candidate).focus();
    await page.keyboard.press("Enter");
    await capture("candidate-menu", compareTargets, false);
    const none = page.getByRole("option", { name: /^none$|^no candidate$/i });
    if (await visible(none).count()) {
      try {
        await visible(none).press("Enter", { timeout: 2_500 });
      } catch {
        facts.observations.push("Keyboard None candidate was not selectable");
      }
      await capture("after-none-candidate", compareTargets, false);
    } else await page.keyboard.press("Escape");
  } else facts.observations.push("Summary candidate selector not rendered");
  if (
    await click(
      page.getByRole("tab", { name: "Data", exact: true }),
      "Summary → Data tab",
    )
  ) {
    await capture("after-data-click", compareTargets, false);
  }
}

async function visitLanes({ page, click, wait, capture, facts }: Arm) {
  if (
    await click(
      page.locator("[data-lane-picker-btn]").or(button(page, "Lanes")),
      "Open Lanes",
    )
  ) {
    const picker = page.locator(".MuiPopover-paper:has([data-lane-picker])");
    await wait(picker, "Lanes picker");
    await capture("lanes-open", taskTargets);
    const last = picker.getByRole("button", { name: /^Trials of / }).last();
    if (await last.count()) {
      // Use the actual scrollport, retaining its keyboard/mouse clipping rules.
      try {
        await last.scrollIntoViewIfNeeded({ timeout: 2_500 });
      } catch {
        facts.observations.push(
          "Last lane trial target could not be scrolled into view",
        );
      }
      await capture("lanes-last-row", taskTargets, false);
      if (await click(last, "Expand last lane trials"))
        await capture("lanes-last-trials", taskTargets, false);
    }
    await page.keyboard.press("Escape");
  }
}

async function visitSideBySide({ page, click, wait, capture, facts }: Arm) {
  await wait(
    page
      .getByTestId("task-compare")
      .or(
        page.getByText(
          /Side by side|Invoice instructions|Compare tasks|Classic experiments (?:can't|can’t|have no)/i,
        ),
      ),
    "Task compare chrome",
    35_000,
  );
  const initial = await capture("initial", taskTargets);
  if (facts.section.includes("classic") || facts.section.includes("mixed"))
    return;
  await visitLanes({ page, wait, click, capture, facts });
  const find = page
    .getByRole("textbox", { name: "Find in steps" })
    .or(
      page.locator('input[placeholder*="steps" i],input[aria-label*="step" i]'),
    );
  if (await visible(find).count()) {
    await visible(find).focus();
    await visible(find).fill("Invoice");
    await capture("find-filled", taskTargets, false);
    await page.keyboard.press("Escape");
  } else facts.observations.push("Find in steps input not rendered");
  const view = button(page, "View options").or(button(page, "View"));
  if (await visible(view).count()) {
    await visible(view).focus();
    await page.keyboard.press("Enter");
    await capture(
      "view-keyboard",
      {
        ...taskTargets,
        menu: byAttr('[role="menu"]'),
        items: byAttr('[role^="menuitem"]'),
      },
      false,
    );
    await page.keyboard.press("Escape");
  }
  const phone = facts.viewport.width <= 420;
  const openSpan = page.getByTestId("open-span").or(button(page, "Open span"));
  if (!(await visible(openSpan).count())) {
    const firstStep = page.locator(
      '[data-step-n] button[aria-expanded="false"]',
    );
    if (await visible(firstStep).count())
      await click(firstStep, "Expand a recorded step");
  }
  if (await visible(openSpan).count()) {
    if (await click(openSpan, "Open recorded span")) {
      const panel = page.getByTestId("tc-span-panel");
      await wait(panel, "Recorded span detail", 6_000);
      await capture("span-open", taskTargets, false);
      const close = panel.getByRole("button", {
        name: /^Close span details$|^Close$/,
      });
      if (await visible(close).count())
        await click(close, "Close recorded span");
      else await page.keyboard.press("Escape");
      await capture("span-after-close", taskTargets, false);
    }
  } else {
    facts.observations.push(
      "Recorded-span opener not rendered after inspecting a step",
    );
  }
  if (phone && (await click(button(page, "Next lane"), "Next lane"))) {
    await capture("next-lane", taskTargets);
    await click(button(page, "Previous lane"), "Previous lane");
  }
  if (
    (await visible(button(page, "Read full story")).count()) &&
    (await click(button(page, "Read full story"), "Read full story"))
  ) {
    await capture("story-open", taskTargets);
    await click(button(page, "Collapse story"), "Collapse story");
  } else if (phone)
    facts.observations.push(
      "Read full story target not rendered in initial viewport",
    );
  if (
    phone &&
    (await click(button(page, "Show the task list"), "Show the task list"))
  ) {
    await capture("task-list-open", taskTargets);
    const search = page.getByRole("textbox", { name: "Find a task" });
    if (await visible(search).count()) await visible(search).fill("Invoice");
    await page.keyboard.press("Escape");
    await capture("task-list-closed", taskTargets, false);
    if (
      await click(button(page, "Show the task list"), "Reopen the task list")
    ) {
      const other = page.locator(
        'button[data-row-label]:not([aria-current="true"])',
      );
      if (await click(other, "Select another task"))
        await capture("another-task", taskTargets, false);
    }
  }
  if (!initial.targets.recordedSteps.length)
    facts.observations.push(
      "No seeded trace steps visibly matched; inspect task-compare and trace preflights",
    );
}

async function visitEvaluations({ page, click, wait, capture, facts }: Arm) {
  const grid = page.locator("[data-results-grid-root]");
  await wait(grid, "Experiment Results grid", 35_000);
  await capture("closed", evaluationsTargets, false);
  const direct = page
    .locator('[data-action="addEvaluations"]')
    .or(button(page, /^Add Evaluations$/i));
  if (await visible(direct).count())
    await click(direct, "Open Add Evaluations");
  else if (
    await click(
      page
        .locator('[data-action-bar="results"]')
        .getByRole("button", { name: "More actions" }),
      "Open Results More actions",
    )
  ) {
    const menu = page
      .locator('[data-menu-item="addEvaluations"]')
      .or(page.getByRole("menuitem", { name: /^Add Evaluations$/i }));
    await wait(menu, "All evaluations menu item", 5_000);
    facts.snapshots["more-menu"] = await collect(page, evaluationsTargets);
    if (
      !(await click(menu, "Open All evaluations")) &&
      (await visible(menu).count())
    ) {
      try {
        await visible(menu).press("Enter", { timeout: 3_000 });
        facts.reached.push("Activated Add evaluations with Enter");
      } catch {
        facts.observations.push("Keyboard could not activate Add evaluations");
      }
    }
  }
  const close = button(page, "Close evaluations");
  if (await wait(close, "Close evaluations")) {
    await capture("drawer-open", evaluationsTargets);
    await visible(close).focus();
    await page.keyboard.press("Escape");
    const afterEscape = await capture(
      "after-escape",
      evaluationsTargets,
      false,
    );
    if (afterEscape.targets.close.length) {
      facts.observations.push(
        "Escape did not dismiss the drawer from Close; test keyboard activation separately",
      );
      await page.keyboard.press("Enter");
      await capture("after-close-enter", evaluationsTargets, false);
    }
  }
}

async function visitAlertsList({ page, wait, capture }: Arm, seed: AlertSeed) {
  await wait(button(page, "Create alert").first(), "Alerts list chrome", 35_000);
  if (seed.alertName)
    await wait(
      page.getByText(seed.alertName, { exact: true }),
      "Seeded real alert row",
    );
  await capture("columns", alertListTargets);
}

async function visitWizard(
  { page, wait, click, capture, facts }: Arm,
  seed: AlertSeed,
) {
  await wait(button(page, "Create alert").first(), "Create alert action", 35_000);
  if (!(await click(button(page, "Create alert").first(), "Start creating alert"))) return;
  const project = page
    .getByRole("combobox", { name: "Project", exact: true })
    .or(page.locator('[data-alert-field="project"]'));
  if (await visible(project).count()) {
    await visible(project).fill(seed.projectName);
    if (
      !(await click(
        page.getByRole("option", { name: seed.projectName, exact: true }),
        "Choose seed project",
      ))
    )
      return;
    if (
      !(await click(
        page
          .locator('[data-alert-project-action="next"]')
          .or(button(page, "Next")),
        "Continue to alert type",
      ))
    )
      return;
  }
  const type = page
    .locator('[data-alert-type-option="span_response_time"]')
    .or(page.getByRole("radio", { name: "Span response time", exact: true }));
  if (!(await click(type, "Select Span response time"))) return;
  const next = page
    .locator('[data-alert-type-action="next"]')
    .or(button(page, "Next"));
  if (!(await click(next, "Enter create-alert Step 2"))) return;
  // Capture immediately without focus, screenshots or scrollIntoView moving the scrollport.
  facts.snapshots["entry-immediate"] = await collect(page, wizardTargets);
  await wait(
    page
      .locator(
        'input[data-alert-field="name"], input[placeholder="Enter alert name"]',
      )
      .or(button(page, "Refresh")),
    "Step 2 configuration",
  );
  await wait(
    page.locator(".alert-chart-wrapper"),
    "Real preview chart",
    15_000,
  );
  await capture("step2", wizardTargets);
  if (facts.viewport.width >= 600) return;

  const traversal: unknown[] = [];
  for (const direction of ["Tab", "Shift+Tab"]) {
    const visited = new Map<string, number>();
    for (let i = 0; i < 75; i += 1) {
      await page.keyboard.press(direction);
      const focused = await page.evaluate(() => {
        const e = document.activeElement;
        if (!e) return null;
        const r = e.getBoundingClientRect();
        const hit = document.elementFromPoint(
          r.left + r.width / 2,
          r.top + r.height / 2,
        );
        const label =
          e.getAttribute("aria-label") ||
          (e as HTMLInputElement).labels?.[0]?.textContent?.trim() ||
          e.textContent?.trim() ||
          e.getAttribute("placeholder");
        const drawer = e.closest(".MuiDrawer-paper");
        return {
          tag: e.tagName,
          role: e.getAttribute("role"),
          label,
          id: e.id || null,
          field: e.getAttribute("data-alert-field"),
          placeholder: e.getAttribute("placeholder"),
          footer: !!e.closest("footer,[data-alert-step-footer]"),
          submit: e.getAttribute("data-alert-form-submit"),
          focusVisible: e.matches(":focus-visible"),
          hitsSelf: !!hit && (hit === e || e.contains(hit)),
          box: {
            left: r.left,
            right: r.right,
            top: r.top,
            bottom: r.bottom,
            width: r.width,
            height: r.height,
          },
          drawerScrollTop: drawer?.scrollTop,
          drawerPresent: !!drawer,
        };
      });
      traversal.push({ direction, ...focused });
      const key = JSON.stringify([
        focused?.tag,
        focused?.label,
        focused?.id,
        focused?.field,
        focused?.role,
      ]);
      visited.set(key, (visited.get(key) ?? 0) + 1);
      if (visited.get(key)! >= 2 && i > 12) break;
    }
  }
  facts.traversal = traversal;
  await capture("after-tab-sweep", wizardTargets, false);
  const grip = visible(page.getByRole("slider", { name: "Chart height" }));
  if (!(await grip.count())) {
    facts.observations.push(
      "Chart height slider unavailable for mouse, touch and keyboard checks",
    );
    return;
  }
  // Use the same real accessible Home action for both BASE and tip, then
  // get a fresh grip rect before each independent gesture.
  for (const gesture of ["mouse", "touch"] as const) {
    const cdp =
      gesture === "touch" ? await page.context().newCDPSession(page) : null;
    try {
      await grip.focus();
      await page.keyboard.press("Home");
      await grip.scrollIntoViewIfNeeded({ timeout: 3_000 });
      await capture(`chart-home-${gesture}`, wizardTargets, false);
      const rect = await grip.boundingBox({ timeout: 3_000 });
      if (!rect) {
        facts.observations.push(
          `Chart height grip has no bounds for ${gesture}`,
        );
        continue;
      }
      const x = Math.round(rect.x + rect.width / 2),
        y = Math.round(rect.y + rect.height / 2);
      if (cdp) {
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchStart",
          touchPoints: [{ x, y }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchMove",
          touchPoints: [{ x, y: y + 120 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchEnd",
          touchPoints: [],
        });
      } else {
        await page.mouse.move(x, y);
        await page.mouse.down();
        await page.mouse.move(x, y + 120, { steps: 8 });
        await page.mouse.up();
      }
      await capture(`chart-${gesture}-drag`, wizardTargets, false);
    } catch (error) {
      facts.observations.push(`${gesture} chart resize: ${problem(error)}`);
    } finally {
      if (cdp) await cdp.detach();
    }
  }
  try {
    await grip.focus();
    await page.keyboard.press("Home");
    await page.keyboard.press("ArrowUp");
    await capture("chart-keyboard-resize", wizardTargets, false);
  } catch (error) {
    facts.observations.push(`Keyboard chart resize: ${problem(error)}`);
  }
}

// A valid small PCM WAV (not a mocked player). Inlined recording bytes are
// immutable run output and require no external media host or response routing.
function wavUrl(hz: number) {
  const rate = 8_000;
  const samples = rate * 2;
  const bytes = Buffer.alloc(44 + samples * 2);
  bytes.write("RIFF", 0);
  bytes.writeUInt32LE(bytes.length - 8, 4);
  bytes.write("WAVEfmt ", 8);
  bytes.writeUInt32LE(16, 16);
  bytes.writeUInt16LE(1, 20);
  bytes.writeUInt16LE(1, 22);
  bytes.writeUInt32LE(rate, 24);
  bytes.writeUInt32LE(rate * 2, 28);
  bytes.writeUInt16LE(2, 32);
  bytes.writeUInt16LE(16, 34);
  bytes.write("data", 36);
  bytes.writeUInt32LE(samples * 2, 40);
  for (let i = 0; i < samples; i += 1)
    bytes.writeInt16LE(
      Math.round(2_000 * Math.sin((hz * 2 * Math.PI * i) / rate)),
      44 + i * 2,
    );
  return `data:audio/wav;base64,${bytes.toString("base64")}`;
}

async function seedCalls(
  actor: TestActor,
  sdk: Awaited<ReturnType<typeof seedSdk>>,
  prefix: string,
) {
  const { dataset, example } = sdk.pair;
  const ids: RunPair["runs"] = [
    randomUUID(),
    randomUUID(),
    randomUUID(),
    randomUUID(),
  ];
  const names = [
    "Confirmed invoice audio recording",
    "Escalated invoice audio recording",
    "Text only invoice reply",
    "Provider reported response with no recording",
  ];
  for (const [i, run] of ids.entries()) {
    await actor.api.post(RUNS, {
      run_id: run,
      dataset_version_id: sdk.version,
      expected_items: [{ example_id: example, trial_number: 1 }],
      evaluator_metric_ids: [],
      metadata: { name: names[i] },
    });
    const text =
      i === 0
        ? "I confirmed the invoice details."
        : "I escalated the mismatch to the accounts team.";
    const audio = (hz: number) => ({
      kind: "audio",
      mime: "audio/wav",
      url: wavUrl(hz),
      duration_ms: 2_000,
    });
    await actor.api.post(`${RUNS}${run}/results/`, {
      items: [
        {
          example_id: example,
          trial_number: 1,
          receipt_key: `${prefix}-call-${i}`,
          status: "completed",
          output: {
            kind: "call",
            call_id: `${prefix}-call-${i}`,
            provider: i === 3 ? "external" : "websocket",
            depth: i === 2 ? "text_only" : "full_voice",
            status: "completed",
            ended_reason:
              i === 3
                ? "Provider ended before delivering a recording"
                : "caller hung up",
            resolved: i === 0,
            duration_ms: 2_000,
            latency_source: i === 3 ? "provider" : "measured",
            recording_status: i < 2 ? "ok" : "missing",
            recording:
              i < 2
                ? { caller: audio(240 + i * 70), agent: audio(420 + i * 80) }
                : null,
            turns: [
              {
                i: 0,
                role: "caller",
                text: "Please confirm the invoice.",
                scripted_text: "Please confirm the invoice.",
                start_ms: 50,
                end_ms: 410,
              },
              {
                i: 1,
                role: "agent",
                text,
                start_ms: 605 + i * 35,
                end_ms: 1_540,
                gap_ms: 195 + i * 35,
                stage_ms: { stt: 35, llm: 90 + i * 35, tts: 70 },
                tool: {
                  name: i === 0 ? "confirm_invoice" : "escalate_invoice",
                  args: { invoice: "DEMO-001" },
                  result: { confirmed: i === 0 },
                  status: "ok",
                },
              },
            ],
            metrics: { resolved: i === 0 },
          },
          score_refs: [],
        },
      ],
    });
  }
  return { ...sdk.pair, runs: ids };
}

const callTargets: Targets = {
  ...taskTargets,
  lens: byAttr('[aria-label^="Call lens"]'),
  firstDifference: {
    selector: 'p,span,button,[role="status"]',
    pattern: "^First difference: turn|^No difference between these calls",
  },
  whatChanged: byAttr('[data-testid="tc-call-changed"]'),
  callVerdicts: byAttr("[data-call-verdict]"),
  statuses: {
    selector: 'p,span,[role="status"]',
    pattern: "Ended:|^Recording missing|^Text only",
  },
  waveformsControl: { selector: controls, pattern: "waveforms" },
  audioLanes: byAttr("[data-audio-lanes]"),
  waveforms: {
    selector: "canvas,[part=wrapper]",
    scope: "[data-audio-lanes]",
    shadows: true,
  },
  speedAndPlay: {
    selector: controls,
    pattern: "Playback speed|^Play|^Pause|playback options",
  },
  transcript: byAttr("[data-call-transcript]"),
  transport: byAttr("[data-transport-time], [data-play-all]"),
  seekTargets: byAttr(
    '[aria-label^="Seek recording"], [aria-label^="Call position"]',
  ),
};

async function visitCall({ page, facts, wait, click, capture }: Arm) {
  await wait(
    page
      .locator('[aria-label^="Call lens"]')
      .or(
        page.getByText(
          /First difference: turn|No difference between these calls/,
        ),
      ),
    "Recorded Call lens",
    35_000,
  );
  await capture("call", callTargets);
  const waveforms = page
    .locator("[data-wave-expand]")
    .or(button(page, /^(Show )?waveforms$/i));
  if (await visible(waveforms).count())
    await click(waveforms, "Open waveforms");
  const canvas = page.locator("[data-audio-lanes] canvas");
  await wait(canvas, "Decoded audio waveform", 8_000);
  await capture("waveforms", callTargets);
  const transport = async () =>
    await page
      .locator("[data-transport-time], [data-play-all]")
      .evaluateAll((elements) =>
        elements.map((element) => ({
          text: element.textContent?.trim(),
          playing: element.getAttribute("data-play-all"),
        })),
      );
  const play = page.locator('[data-play-all="paused"]');
  const beforePlay = await transport();
  if (await click(play, "Play recorded audio")) {
    const playing = page.locator('[data-play-all="playing"]');
    await wait(playing, "Transport reports playback", 2_500);
    const afterPlay = await transport();
    if (await visible(playing).count())
      await click(playing, "Pause recorded audio");
    facts.observations.push(
      `Playback transport: ${JSON.stringify({ beforePlay, afterPlay })}`,
    );
  }
  const seek = page
    .locator(
      '[aria-label^="Seek recording"], [aria-label^="Call position"], [data-audio-lanes] [part="wrapper"]',
    )
    .or(canvas);
  const beforeSeek = await transport();
  if (await click(seek, "Seek in recorded audio")) {
    const afterSeek = await transport();
    facts.observations.push(
      `Seek transport: ${JSON.stringify({ beforeSeek, afterSeek })}`,
    );
    await capture("after-seek", callTargets, false);
  }
}

function taskReceipt(read: Awaited<ReturnType<typeof endpoint>>) {
  const { result, ...receipt } = read;
  const data = result as
    | {
        row?: unknown;
        lanes?: {
          run_id: string;
          label: string;
          name?: string;
          ran_row: boolean;
          trials: {
            no_trace_reason: string;
            steps?: { name: string }[];
            story?: { text: string }[];
            output?: {
              kind?: string;
              recording?: { caller?: unknown; agent?: unknown };
              depth?: string;
              turns?: unknown[];
            };
          }[];
        }[];
      }
    | undefined;
  return {
    ...receipt,
    lanes: data?.lanes?.map((lane) => ({
      id: lane.run_id,
      label: lane.label,
      name: lane.name,
      ranRow: lane.ran_row,
      trials: lane.trials.map((t) => ({
        noTrace: t.no_trace_reason,
        steps: t.steps?.map((step) => step.name),
        story: t.story?.map((beat) => beat.text),
        outputKind: t.output?.kind,
        depth: t.output?.depth,
        turns: t.output?.turns?.length,
        audio: Boolean(
          t.output?.recording?.agent && t.output?.recording?.caller,
        ),
      })),
    })),
  };
}

// Keep Chromium off external networks without routing away real product API reads.
test.use({
  // Publish only the value-free browser evidence written below, not Playwright
  // transport traces that may include the setup requests' authentication.
  trace: "off",
  launchOptions: {
    args: [
      "--proxy-server=http://127.0.0.1:9",
      "--proxy-bypass-list=localhost;127.0.0.1;[::1]",
    ],
  },
});

// Expensive, record-only and explicitly arm-selected; not an assertion catalog flow.
test.skip(
  !process.env.E2E_ARM,
  "Set E2E_ARM=base or tip to record the managed build",
);

test(
  "EXP-E2E-015: record comparison, evaluation and alert dialogs at narrow and desktop widths",
  {
    tag: ["@managed-observation", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "EXP-E2E-015",
      area: "experiments",
      userGoal:
        "Inspect saved runs, compare steps and recordings, read evaluations and configure an alert from a phone or desktop",
      steps: [
        "use comparison tabs, lane picker and Summary selectors",
        "open native and Classic Side by side, including recorded Call lanes",
        "open and keyboard-dismiss All evaluations; inspect Alerts and enter the configuration step",
      ],
      backendChecks: [
        "real API receipts for the bounded task comparison, recorded steps, audio lane shape, and unpinned evaluation read",
        "real alert row and preview requests from a fresh, scoped project",
      ],
    }),
  },
  async ({ context, actor, probe }, info) => {
    test.setTimeout(1_800_000);
    const arm = process.env.E2E_ARM;
    if (arm !== "base" && arm !== "tip")
      throw new Error("E2E_ARM must be base or tip");
    for (const url of [
      E2E.appUrl,
      E2E.apiUrl,
      E2E.collectorUrl,
      E2E.mockLlmUrl,
    ]) {
      if (!["localhost", "127.0.0.1", "[::1]"].includes(new URL(url).hostname))
        throw new Error("Managed local stack only");
    }
    const diagnostic = process.env.OME146_FINISH_B_DIAGNOSTIC;
    if (diagnostic && !/^[a-z][a-z0-9-]*$/.test(diagnostic))
      throw new Error("Diagnostic output suffix must be a lowercase slug");
    const out = diagnostic
      ? join(
          "/srv/fleet/work/e2e-scratch/ome146-logs",
          `managed-${arm}-${diagnostic}`,
        )
      : join(OUT, `managed-${arm}`);
    mkdirSync(out, { recursive: true });
    const prefix = `finishb-${info.workerIndex}-${Date.now().toString(36)}`;
    const issues: string[] = [];
    const seeds: Record<string, unknown> = {};
    const preflight: Record<string, unknown> = {};
    const cases: Case[] = [];
    const save = () =>
      writeFileSync(
        join(out, "facts.json"),
        `${JSON.stringify({ arm, seeds, preflight, issues, cases }, null, 2)}\n`,
      );
    save();
    const trySeed = async <T>(section: string, fn: () => Promise<T>) => {
      try {
        const result = await test.step(`Seed ${section}`, fn);
        seeds[section] = result;
        save();
        return result;
      } catch (error) {
        issues.push(`${section} NOT REACHED: ${problem(error)}`);
        save();
        return undefined;
      }
    };
    const probeTask = async (label: string, pair: RunPair, row: string) => {
      try {
        preflight[label] = taskReceipt(
          await endpoint(actor, datasetPath(pair.dataset, "task-compare"), {
            runs: pair.runs.join(","),
            row,
          }),
        );
      } catch (error) {
        issues.push(`${label} preflight: ${problem(error)}`);
      }
      save();
    };
    const only = (process.env.OME146_FINISH_B_ONLY ?? "")
      .split(",")
      .filter(Boolean);
    const widths = (process.env.OME146_FINISH_B_WIDTHS ?? "")
      .split(",")
      .filter(Boolean)
      .map(Number);
    const include = (...sections: string[]) =>
      only.length === 0 || sections.some((section) => only.includes(section));
    const walk = async (
      name: string,
      url: string,
      viewports: readonly Viewport[],
      fn: (run: Arm) => Promise<void>,
    ) => {
      if (!include(name)) return;
      for (const viewport of viewports.filter(
        (v) => !widths.length || widths.includes(v.width),
      )) {
        cases.push(
          await test.step(`${name} · ${viewport.width}×${viewport.height} ${viewport.theme}`, () =>
            recordCase(context, out, name, viewport, url, fn)),
        );
        save();
      }
    };
    const sdk = include(
      "compare-data",
      "summary-sdk",
      "side-by-side-sdk",
      "side-by-side-classic",
      "side-by-side-mixed",
      "recorded-call",
    )
      ? await trySeed("SDK pair", () => seedSdk(actor, prefix, issues))
      : undefined;
    const alerts = include("alerts-list", "alerts-wizard")
      ? await trySeed("Alerts project and row", () =>
          seedAlerts(actor, prefix, issues),
        )
      : undefined;
    if (sdk && include("side-by-side-sdk") && !sdk.traceReceipts.length) {
      await probeTask(
        "SDK task (untraced fixture)",
        sdk.pair,
        sdk.pair.example,
      );
    }
    if (sdk?.traceReceipts.length && include("side-by-side-sdk")) {
      // Allow asynchronous ClickHouse visibility before the tracing preflight.
      await expect
        .poll(
          async () => {
            await probeTask("SDK task", sdk.pair, sdk.pair.example);
            const receipt = preflight["SDK task"] as
              | ReturnType<typeof taskReceipt>
              | undefined;
            return (
              receipt?.lanes?.every((lane) =>
                lane.trials.some((trial) => Boolean(trial.steps?.length)),
              ) ?? false
            );
          },
          { ...POLL.SPAN_VISIBLE, timeout: 40_000 },
        )
        .toBe(true)
        .catch(() => {
          issues.push(
            "SDK joined trace steps not confirmed by 40-second preflight; recording browser state anyway",
          );
          save();
        });
    }
    const classic =
      sdk && include("side-by-side-classic", "side-by-side-mixed")
        ? await trySeed("Classic and mixed", () =>
            seedClassic(actor, sdk.pair, sdk.col, prefix),
          )
        : undefined;
    const calls =
      sdk && include("recorded-call")
        ? await trySeed("Recorded Call", () => seedCalls(actor, sdk, prefix))
        : undefined;
    const exec = include("summary-exec", "side-by-side-exec", "evaluations")
      ? await trySeed("Execution pair", () =>
          seedExec(actor, probe, `${prefix}-summary-selector`, info),
        )
      : undefined;
    if (classic) {
      // Use the immutable SDK example, not the legacy row ID: creating the
      // Classic experiments can introduce a newer mapping for the same row.
      await probeTask("Classic task", classic.classic, classic.classic.example);
      await probeTask("MIXED task", classic.mixed, classic.mixed.example);
    }
    if (calls) await probeTask("Recorded Call task", calls, calls.example);
    if (exec) {
      await probeTask("Execution task", exec.pair, exec.pair.example);
      const pin = await endpoint(actor, datasetPath(exec.pair.dataset, "runs"));
      const { result: catalog, ...pinReceipt } = pin;
      preflight["Experiment pin"] = {
        ...pinReceipt,
        pinnedRun: (catalog as { pinned_run_id?: string | null })
          ?.pinned_run_id,
      };
      const ci = await Promise.all(
        exec.pair.runs.map((run_id) =>
          endpoint(actor, `${EXPERIMENTS}${exec.experiment}/ci-summary/`, {
            run_id,
          }),
        ),
      );
      preflight["Experiment CI summary"] = ci.map(
        ({ result: _ignored, ...status }) => status,
      );
      save();
    }
    if (sdk) {
      await walk(
        "compare-data",
        compareLink(sdk.pair, "data"),
        VIEWPORTS,
        visitData,
      );
      await walk(
        "summary-sdk",
        compareLink(sdk.pair, "summary"),
        VIEWPORTS,
        visitSummary,
      );
      await walk(
        "side-by-side-sdk",
        compareLink(sdk.pair, "tasks"),
        VIEWPORTS,
        visitSideBySide,
      );
    }
    if (classic) {
      await walk(
        "side-by-side-classic",
        compareLink(classic.classic, "tasks"),
        VIEWPORTS,
        visitSideBySide,
      );
      await walk(
        "side-by-side-mixed",
        compareLink(classic.mixed, "tasks"),
        VIEWPORTS,
        visitSideBySide,
      );
    }
    if (calls)
      await walk(
        "recorded-call",
        `${compareLink(calls, "tasks")}&depth=call`,
        VIEWPORTS,
        visitCall,
      );
    if (exec) {
      await walk(
        "summary-exec",
        compareLink(exec.pair, "summary"),
        VIEWPORTS,
        visitSummary,
      );
      await walk(
        "side-by-side-exec",
        compareLink(exec.pair, "tasks"),
        VIEWPORTS,
        visitSideBySide,
      );
      await walk(
        "evaluations",
        experimentLink(exec.experiment, exec.pair),
        VIEWPORTS,
        visitEvaluations,
      );
    }
    if (alerts) {
      await walk("alerts-list", ALERTS, VIEWPORTS, (run) =>
        visitAlertsList(run, alerts),
      );
      await walk("alerts-wizard", ALERTS, [...VIEWPORTS, SHORT], (run) =>
        visitWizard(run, alerts),
      );
    }
    save();
  },
);
