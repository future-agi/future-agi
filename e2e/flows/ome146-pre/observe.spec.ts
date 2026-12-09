import type { Locator, Page } from "@playwright/test";
import { ApiError } from "../../lib/api-client";
import { E2E } from "../../lib/env";
import { test, expect } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { sendTrace, type SeededTrace } from "../../lib/otlp";
import { POLL } from "../../lib/state-probe";
import { areaRecorder, WALK_VIEWPORTS, walkStep } from "./walk-kit";

type Walk = Parameters<Parameters<typeof walkStep>[4]>[0];

// ObserveListView.jsx opens this project route; TraceGrid.jsx renders the visible grid.
const OBSERVE = "/dashboard/observe";
// TraceGrid is an AG Grid server-side model: wait for a non-loading center row
// after navigation, then scope the name cell to that rendered row.
const TRACE_ROWS =
  ".clean-data-table:visible .ag-center-cols-container .ag-row[row-id]:not(.ag-row-loading)";
const TRACE_NAME_COL = '[col-id="trace_name"]';
const TRACE_NAMES = `${TRACE_ROWS} ${TRACE_NAME_COL}`;
const UI_READY = 60_000;
// ProjectSerializer + ProjectViewSet.create, also used in error-feed-empty-projects.spec.ts.
const PROJECT_CREATE = "/tracer/project/";
const ROOTS = ["Answer a shipping question", "Explain the return window"];
const CHILD = "Compose support reply";
const RAW_START = "REFERENCE NOTE: ";
const RAW_TAIL = "END OF REFERENCE NOTE";
const STEPS = [
  "01-traces-list",
  "02-trace-tree",
  "03-span-input-output",
  "04-span-raw",
  "05-trace-return",
  "06-sessions",
  "07-empty-project",
];

const goto = (page: Page, url: string) =>
  page.goto(url, { waitUntil: "domcontentloaded", timeout: UI_READY });
const traceCell = (page: Page, name: string, traceId?: string) =>
  page
    .locator(
      `${TRACE_ROWS}${traceId ? `[row-id="${traceId}"]` : ""} ${TRACE_NAME_COL}`,
    )
    .getByText(name, { exact: true });
const traceDrawer = (page: Page) =>
  page.locator(".MuiDrawer-paper:visible").filter({
    has: page.getByRole("button", { name: "Copy Trace ID", exact: true }),
  });
const tree = (drawer: Locator) =>
  drawer.getByRole("region", { name: "Trace Tree", exact: true });
// Span rows are role=treeitem; use their own text rather than a locator rooted
// at the drawer. The latter does not stay relative while Playwright evaluates
// `has`, which made visible rows look absent in the pre-walk.
const treeRow = (drawer: Locator, name: string) =>
  tree(drawer).getByRole("treeitem").filter({
    hasText: name,
  });

function seedIssue(stage: string, error: unknown): string {
  // ApiError and Playwright transport logs may contain response bodies or headers.
  const why =
    error instanceof ApiError
      ? `HTTP ${error.status}`
      : error instanceof Error
        ? error.message.split("\n")[0].slice(0, 180)
        : "unknown error";
  return `Seed ${stage}: ${why}`;
}

test(
  "OBS-E2E-146: record the Observe trace inspection walk",
  {
    tag: ["@flow", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "OBS-E2E-146",
      area: "ome146-pre",
      userGoal:
        "Explore a project, inspect what a trace and its spans did, and return to the list.",
      steps: STEPS,
      browserChecks: [
        "Record-only screenshots and observations at desktop light, phone light, and desktop dark.",
      ],
    }),
  },
  async ({ context, actor, request, probe }, testInfo) => {
    test.setTimeout(1_200_000);
    const rec = areaRecorder("observe", process.env.E2E_ARM ?? "base");
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const populated = { name: `Support assistant ${suffix}`, id: "" };
    const empty = { name: `Uninstrumented project ${suffix}`, id: "" };
    const externalSessionId = `support-conversation-${suffix}`;
    const traces: (SeededTrace & { rootName: string })[] = [];
    let sessionId: string | undefined;

    for (const project of [populated, empty]) {
      try {
        const body = await actor.api.post<{ result: { project_id: string } }>(
          PROJECT_CREATE,
          {
            name: project.name,
            trace_type: "observe",
            model_type: "GenerativeLLM",
          },
        );
        if (!body.result?.project_id)
          throw new Error("project create returned no project ID");
        project.id = body.result.project_id;
      } catch (error) {
        rec.issues.push(seedIssue(project.name, error));
      }
    }

    // Fixture provisioning mints a personal pair via POST /accounts/key/generate_secret_key/.
    // Same /v1/traces path and input.value / output.value / session.id attributes as OBS-E2E-065.
    const reference =
      RAW_START +
      "Check the item status against the current support policy. ".repeat(13) +
      RAW_TAIL;
    for (const [i, rootName] of ROOTS.entries()) {
      const start = BigInt(Date.now() - 30_000 - i * 10_000) * 1_000_000n;
      const identity = {
        "session.id": externalSessionId,
        "user.id": "demo-customer",
      };
      try {
        const receipt = await sendTrace(request, {
          collectorUrl: E2E.collectorUrl,
          apiKey: actor.apiKey,
          secretKey: actor.secretKey,
          projectName: populated.name,
          rootName,
          childName: CHILD,
          resourceAttributes: { project_type: "observe" },
          startTimeUnixNano: start,
          endTimeUnixNano: start + 320_000_000n,
          rootAttributes: { ...identity, "input.value": rootName },
          childAttributes: {
            ...identity,
            "input.value": JSON.stringify({ question: rootName, reference }),
            "output.value": JSON.stringify({
              reply:
                i === 0
                  ? "Your package is on the way and should arrive tomorrow."
                  : "You can return an unused item within 30 days.",
            }),
            "gen_ai.usage.input_tokens": 180,
            "gen_ai.usage.output_tokens": 16,
          },
        });
        traces.push({ ...receipt, rootName });
      } catch (error) {
        rec.issues.push(seedIssue(rootName, error));
      }
    }

    // Read-only seed sanity: don't mistake an OTLP acknowledgement for a visible trace.
    const selected = traces[0];
    if (selected) {
      try {
        await expect
          .poll(
            async () =>
              (
                await probe.ch<{ project_id: string }>(
                  "SELECT project_id FROM traces FINAL WHERE id = {t:UUID} AND is_deleted = 0",
                  { t: selected.traceId },
                )
              ).some((row) => !populated.id || row.project_id === populated.id),
            POLL.SPAN_VISIBLE,
          )
          .toBe(true);
      } catch {
        rec.issues.push(
          "Seed readiness: the curated trace was not confirmed in the Observe project.",
        );
      }
      try {
        await expect
          .poll(async () => {
            const [row] = await probe.ch<{ trace_session_id: string }>(
              "SELECT trace_session_id FROM trace_sessions FINAL WHERE external_session_id = {s:String} AND is_deleted = 0",
              { s: externalSessionId },
            );
            sessionId = row?.trace_session_id;
            return Boolean(sessionId);
          }, POLL.SPAN_VISIBLE)
          .toBe(true);
      } catch {
        rec.issues.push(
          "Seed readiness: the grouped session ID was not confirmed.",
        );
      }
    }
    Object.assign(rec.seeds, {
      populated,
      empty,
      traces,
      externalSessionId,
      sessionId,
    });
    rec.save();

    const primaryTraceName = selected?.rootName ?? ROOTS[0];
    const primaryTraceCell = (page: Page) =>
      traceCell(page, primaryTraceName, selected?.traceId);
    const enterProject = async (
      w: Walk,
      project: typeof populated,
      fromList = false,
    ) => {
      if (fromList || !project.id) {
        await goto(w.page, OBSERVE);
        const row = w.page
          .getByText(project.name, { exact: true })
          .filter({ visible: true });
        const found = await w.wait(
          row,
          `project row: ${project.name}`,
          UI_READY,
        );
        if (fromList) await w.shot("observe-landing");
        if (found && (await w.click(row, `open ${project.name}`))) return;
        if (!project.id) {
          w.note("No seeded project ID available for direct navigation.");
          return;
        }
        w.note(
          "Using the project URL because the project row could not be opened.",
        );
      }
      await goto(
        w.page,
        `${OBSERVE}/${project.id}/llm-tracing?selectedTab=trace`,
      );
    };

    const openTrace = async (w: Walk) => {
      await enterProject(w, populated);
      // The seeded server-side row is the readiness signal; an earlier generic
      // grid wait can time out just before the same row becomes available.
      const cell = primaryTraceCell(w.page);
      if (
        !(await w.wait(cell, `trace row: ${primaryTraceName}`, UI_READY)) ||
        !(await w.click(cell, "open trace"))
      )
        return false;
      const drawer = traceDrawer(w.page);
      // A failed real read is still evidence; don't wait only on the success tree.
      await w.wait(
        tree(drawer).or(
          drawer.getByText("Unable to load trace", { exact: true }),
        ),
        "trace drawer content",
        UI_READY,
      );
      return w.wait(tree(drawer), "Trace Tree", 3_000);
    };
    const selectChild = async (w: Walk) => {
      if (!(await openTrace(w))) return false;
      const item = treeRow(traceDrawer(w.page), CHILD);
      return (
        (await w.wait(item, `child span: ${CHILD}`)) &&
        (await w.click(item, "select child span"))
      );
    };

    for (const viewport of WALK_VIEWPORTS) {
      await walkStep(context, rec, STEPS[0], viewport, async (w) => {
        await enterProject(w, populated, true);
        await w.wait(
          primaryTraceCell(w.page),
          `trace row: ${primaryTraceName}`,
          UI_READY,
        );
        w.note(
          `Visible trace names: ${JSON.stringify(await w.page.locator(TRACE_NAMES).allTextContents())}`,
        );
        await w.shot("trace-list");
      });

      await walkStep(context, rec, STEPS[1], viewport, async (w) => {
        const opened = await openTrace(w);
        if (opened) {
          const drawer = traceDrawer(w.page);
          // TraceDetailDrawerV2 selects the root on load. Clicking it again
          // on desktop would deselect it, so confirm the selection instead.
          const root = treeRow(drawer, primaryTraceName).and(
            drawer.getByRole("treeitem", { selected: true }),
          );
          await w.wait(root, "root span selected");
          await w.wait(treeRow(drawer, CHILD), "nested child span");
        }
        await w.shot(opened ? "trace-tree" : "trace-unavailable");
      });

      await walkStep(context, rec, STEPS[2], viewport, async (w) => {
        const selectedChild = await selectChild(w);
        const drawer = traceDrawer(w.page);
        if (selectedChild)
          await w.wait(
            drawer.getByText("Input", { exact: true }),
            "Input card",
            UI_READY,
          );
        await w.shot(
          selectedChild ? "input-and-span-details" : "span-unavailable",
        );
        if (selectedChild) {
          const output = drawer.getByText("Output", { exact: true });
          if (await w.wait(output, "Output card")) {
            await output.first().scrollIntoViewIfNeeded({ timeout: 5_000 });
            await w.shot("output");
          }
        }
      });

      await walkStep(context, rec, STEPS[3], viewport, async (w) => {
        const drawer = traceDrawer(w.page);
        // SpanDetailPane.jsx: the Input title and its per-card Raw button share a header.
        const input = drawer.getByText("Input", { exact: true });
        if (
          !(await selectChild(w)) ||
          !(await w.wait(input, "Input card")) ||
          !(await w.click(
            input
              .locator("..")
              .getByRole("button", { name: "Raw", exact: true }),
            "Input Raw mode",
          ))
        ) {
          return w.shot("raw-unavailable");
        }
        const code = drawer
          .locator("pre code")
          .filter({ hasText: RAW_START })
          .first();
        if (!(await w.wait(code, "long Raw input")))
          return w.shot("raw-input-missing");
        const rawRegion = drawer.getByRole("region", {
          name: "Raw Input",
          exact: true,
        });
        const cue = drawer.getByText(
          /Scroll horizontally to read the full line/,
        );
        // SpanDetailPane wraps Raw on phones; the cue is only for overflowing desktop cards.
        if (viewport.width > 390)
          await w.wait(cue, "horizontal scroll cue", 5_000);
        const canScroll = await rawRegion.isVisible();
        const format = await code.evaluate(
          (el, tail) => ({
            whiteSpace: getComputedStyle(el).whiteSpace,
            overflowWrap: getComputedStyle(el).overflowWrap,
            tailPresent: el.textContent?.includes(tail) ?? false,
          }),
          RAW_TAIL,
        );
        w.note(
          `Raw input: ${JSON.stringify({ ...format, cueVisible: await cue.isVisible(), scrollRegion: canScroll })}`,
        );
        await w.shot("raw-input");
        if (canScroll) {
          const initial = await rawRegion.evaluate((el) => ({
            width: el.clientWidth,
            content: el.scrollWidth,
            left: el.scrollLeft,
          }));
          await rawRegion.hover({ timeout: 5_000 });
          await w.page.mouse.wheel(initial.content, 0);
          await w.shot("after-sideways-scroll");
          w.note(
            `Raw scroll region: ${JSON.stringify({ ...initial, leftAfter: await rawRegion.evaluate((el) => el.scrollLeft) })}`,
          );
        }
      });

      await walkStep(context, rec, STEPS[4], viewport, async (w) => {
        const selectedChild = await selectChild(w);
        const drawer = traceDrawer(w.page);
        if (
          selectedChild &&
          viewport.width === 390 &&
          (await w.click(
            drawer.getByRole("button", { name: "Back to spans", exact: true }),
            "Back to spans",
          ))
        ) {
          await w.wait(tree(drawer), "trace tree restored");
          await w.shot("back-to-spans");
        }
        if (
          await w.click(
            drawer.getByRole("button", { name: /^Close(?: \(Esc\))?$/ }),
            "close trace drawer",
          )
        ) {
          await drawer
            .waitFor({ state: "hidden", timeout: 5_000 })
            .catch(() => w.note("Trace drawer did not close."));
          await w.wait(
            primaryTraceCell(w.page),
            "trace row after closing",
            UI_READY,
          );
        }
        await w.shot("after-close-attempt");
      });

      await walkStep(context, rec, STEPS[5], viewport, async (w) => {
        await enterProject(w, populated);
        // ObserveTabBar uses buttons for the fixed tabs; Session-grid keys rows by the internal ID.
        const sessions = w.page.getByRole("button", {
          name: "Sessions",
          exact: true,
        });
        if (
          (await w.wait(sessions, "Sessions tab", UI_READY)) &&
          (await w.click(sessions, "open Sessions"))
        ) {
          const row = sessionId ? `.ag-row[row-id="${sessionId}"]` : ".ag-row";
          const cell = w.page.locator(`${row} [col-id="session_id"]:visible`);
          await w.wait(
            cell.or(
              w.page.getByText("No sessions in this time range", {
                exact: true,
              }),
            ),
            "Sessions list result",
            UI_READY,
          );
          w.note(
            `Visible session row labels: ${JSON.stringify(await cell.allTextContents())}`,
          );
        }
        await w.shot("sessions");
      });

      await walkStep(context, rec, STEPS[6], viewport, async (w) => {
        await enterProject(w, empty);
        const overlay = w.page.getByText("No traces found", { exact: true });
        const reached = await w.wait(overlay, "empty trace grid", UI_READY);
        await w.shot(reached ? "empty-trace-grid" : "empty-state-unconfirmed");
      });
    }
  },
);
