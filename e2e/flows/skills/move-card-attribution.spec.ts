import { randomUUID } from "node:crypto";
import { test, expect, signInThroughPage } from "../../lib/page-sign-in";
import { newBackendRequest } from "../../lib/backend-request";
import { createTraceScenario, type Agent } from "../../lib/skill-trace-scenario";
import { flowAnnotation } from "../../lib/flow-meta";

// The move card compares a production move; the app asks for whatever
// production points to, as in label-move-rollback.spec.ts.
const LABEL = "production";
// Refund-only and two-skill requests on each side of the move. Every number
// differs, so a swapped side or kind fails. Each side has at least 30 traces
// (runtimeCopy.js:MIN_TRACES), and so do the refund-only traces, so the
// "Only this skill" rows are not low-sample.
const ALONE_BEFORE = 31;
const BOTH_BEFORE = 12;
const ALONE_AFTER = 33;
const BOTH_AFTER = 14;
// runtimeCopy.js:moveTitle with label "production".
const moveTitle = (from: number, to: number) =>
  new RegExp(
    `^Production moved from v${from} to v${to} · \\d+ hours each side$`,
  );
// runtimeCopy.js:ATTRIBUTION_TITLE, CO_LOADED, CO_LOADED_CHANGED and
// ONLY_THIS_SKILL.
const ATTRIBUTION_TITLE = "Other skills in these traces";
const CO_LOADED = "Skills also loaded in these traces";
const CO_LOADED_CHANGED = "Version changed";
const ONLY_THIS_SKILL = "Only this skill";
// runtimeCopy.js:onlyThisSkillAgents(1): the one billing agent has refund-only
// traces on both sides.
const ONE_AGENT_BOTH_SIDES = "1 agent has such traces on both sides.";
// runtimeCopy.js:attributionCounts.
const attributionCounts = (
  before: { traces: number; multi: number },
  after: { traces: number; multi: number },
) =>
  `Also loaded another skill: ${before.multi} of ${before.traces} traces before, ${after.multi} of ${after.traces} traces after`;
// runtimeCopy.js:coLoadedLine for one version on each side.
const coLoadedLine = (
  from: number,
  to: number,
  beforeTraces: number,
  afterTraces: number,
) =>
  `v${from} before, v${to} after · ${beforeTraces} traces before, ${afterTraces} traces after`;
// ProductionMoveCard.jsx:sideValue names each trace number
// "<metric phrase> <side>: open traces".
const tracesLink = (side: "before" | "after") => `traces ${side}: open traces`;
// layouts/dashboard/config-navigation.jsx: the sidebar item for the library.
const NAV_SKILLS = "Skills";
// sections/skills/library/SkillsLibraryView.jsx: the page title and the
// search field, as library-frontmatter-filter.spec.ts reads them.
const LIBRARY_TITLE = "Skills";
const SEARCH_SKILLS = "Search skills";
// sections/skills/detail/SkillDetailView.jsx: the tab strip's aria-label and
// TAB_LABELS.runtime (runtimeCopy.js:RUNTIME_TAB).
const DETAIL_TABS = "Skill detail";
const RUNTIME_TAB = "Runtime";
// One browser action's first-paint budget, as in the observe flows
// (e2e/README.md: UI_READY).
const UI_READY = 60_000;

// Collapse span revisions first, as skill-traces.spec.ts does, so a deleted or
// re-versioned load is never counted.
const liveLoads = `(SELECT project_id, trace_id,
    argMax(attrs_string['fi.skill.version_id'], _version) AS skill_version_id,
    argMax(attrs_string['fi.skill.id'], _version) AS skill_id
  FROM spans GROUP BY project_id, trace_id, id
  HAVING argMax(is_deleted, _version) = 0 AND argMax(name, _version) = 'skill.load')`;
const verifiedLoads = `(SELECT * FROM ${liveLoads} WHERE skill_version_id != '')`;

type LabelRow = { name: string; version: number };
type HistoryRow = {
  event_id: string;
  label: string;
  from_version: number | null;
  to_version: number | null;
};
type MetricRow = {
  metric: string;
  before: number | null;
  after: number | null;
};
type Attribution = {
  available: boolean;
  reason?: string;
  before: { traces: number; multi_skill_traces: number };
  after: { traces: number; multi_skill_traces: number };
  co_loaded: {
    skill_id: string;
    name: string;
    before_versions: number[];
    after_versions: number[];
    before_traces: number;
    after_traces: number;
    changed: boolean;
  }[];
  unrecognized: { before: number; after: number };
  only_this_skill: { agents: number; metrics: MetricRow[] };
};

test(
  "SKILLS-E2E-134: an operator sees which other skills loaded in the traces behind a production label move",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SKILLS-E2E-134",
      area: "skills",
      userGoal:
        "See which other skills loaded in the traces around a production move, which of them changed version in the same window, and the numbers for traces that loaded only this skill",
      steps: [
        "serve refund-only and refund-plus-tone requests from one agent on v1 of both skills",
        "move refund's production label to v2 and tone's production label to v2",
        "serve refund-only and refund-plus-tone requests again",
        "open refund's Runtime tab at the move card and read Other skills in these traces",
      ],
      backendChecks: [
        "the comparison's attribution counts each side's traces and the ones that also loaded another skill",
        "tone is the only co-loaded skill, named from the workspace catalogue, with v1 before and v2 after and marked changed",
        "the Only this skill trace counts equal a ClickHouse count of refund traces with no other verified skill.load",
      ],
    }),
  },
  async ({ actor, page, probe }, info) => {
    // Scenario setup 60 s + four SDK emits of up to 90 s each + trace wait
    // 45 s + attribution wait 60 s, then sign-in and six UI steps of up to
    // UI_READY each.
    test.setTimeout(960_000);
    // Seeding runs over an API request context as the page-sign-in actor, in
    // the workspace the actor signs in to; the browser gets no session from it.
    const http = await newBackendRequest();
    try {
      const s = await createTraceScenario(actor, http);
      try {
        const suffix = randomUUID().slice(0, 8);
        const skillId = s.refund.id;
        // Every skill the app reads follows its production label, so tone
        // moves to v2 with it. The credential grants v1 by id and production
        // by label.
        const following = (agent: Agent) => {
          for (const skill of agent.skills) skill.selector = { label: LABEL };
          return agent;
        };
        const alone = following(s.agent("billing", [s.refund], false));
        const both = following(s.agent("billing", [s.refund, s.tone], false));
        // One emit puts all its agents in one trace, so each kind is its own
        // emit.
        s.emit("python", [alone], { requests: ALONE_BEFORE });
        s.emit("python", [both], { requests: BOTH_BEFORE });

        const v2 = await s.publishV2();
        const moveLabel = async (id: string, note: string) => {
          const detail = (await s.call("GET", `${id}/`)) as {
            release_revision: number;
          };
          return (await s.call("PUT", `${id}/labels/${LABEL}/`, {
            version: 2,
            expected_version: 1,
            expected_release_revision: detail.release_revision,
            note,
          })) as LabelRow;
        };
        expect((await moveLabel(skillId, `e2e move ${suffix}`)).version).toBe(2);
        const history = (await s.call(
          "GET",
          `${skillId}/labels/history/?label=${LABEL}`,
        )) as { results: HistoryRow[] };
        const moves = history.results.filter(
          (row) => row.from_version === 1 && row.to_version === 2,
        );
        expect(moves).toHaveLength(1);
        const moveId = moves[0].event_id;

        // A second version of tone, as SkillTraceScenario.publishV2 does for
        // refund.
        const toneDetail = (await s.call("GET", `${s.tone.id}/`)) as {
          release_revision: number;
        };
        const tone2 = (await s.call("POST", "publish/", {
          files: [
            {
              path: "SKILL.md",
              content: `---\nname: ${s.tone.name}\ndescription: Review an updated synthetic tone.\n---\nRevised tone instructions.\n`,
            },
          ],
          labels: [],
          expected_release_revision: toneDetail.release_revision,
          acknowledge_warnings: true,
        })) as { version: { id: string; number: number } };
        expect(tone2.version.number).toBe(2);
        expect((await moveLabel(s.tone.id, `e2e tone ${suffix}`)).version).toBe(
          2,
        );

        s.emit("python", [alone], { requests: ALONE_AFTER });
        s.emit("python", [both], { requests: BOTH_AFTER });
        // Runtime pins its window at mount; wait for every request first.
        const beforeTraces = ALONE_BEFORE + BOTH_BEFORE;
        const afterTraces = ALONE_AFTER + BOTH_AFTER;
        await s.waitForTraces(beforeTraces + afterTraces);

        const comparison = `comparison/?${new URLSearchParams({
          resource_id: skillId,
          label: LABEL,
          event_id: moveId,
          window: "24h",
        })}`;
        const attribution = async () =>
          (
            (await s.call("GET", comparison)) as {
              attribution: Attribution | null;
            }
          ).attribution;
        // A soft-failed member read answers {available: false, reason}; name
        // it here instead of failing later on a missing locator.
        await expect
          .poll(
            async () => {
              const read = await attribution();
              return read?.available
                ? { before: read.before, after: read.after }
                : read;
            },
            {
              message:
                "the comparison carries an available attribution with every seeded trace",
              timeout: 60_000,
              intervals: [1_000, 2_000, 5_000],
            },
          )
          .toEqual({
            before: { traces: beforeTraces, multi_skill_traces: BOTH_BEFORE },
            after: { traces: afterTraces, multi_skill_traces: BOTH_AFTER },
          });
        const read = (await attribution())!;
        expect(read.unrecognized).toEqual({ before: 0, after: 0 });
        expect(read.co_loaded).toEqual([
          {
            skill_id: s.tone.id,
            name: s.tone.name,
            before_versions: [1],
            after_versions: [2],
            before_traces: BOTH_BEFORE,
            after_traces: BOTH_AFTER,
            changed: true,
          },
        ]);
        expect(read.only_this_skill.agents).toBe(1);
        const onlyTraces = read.only_this_skill.metrics.find(
          (row) => row.metric === "traces",
        );
        expect([onlyTraces?.before, onlyTraces?.after]).toEqual([
          ALONE_BEFORE,
          ALONE_AFTER,
        ]);
        // Independently: refund traces with no other verified skill.load, by
        // the refund version they loaded.
        const single = await probe.ch<{
          skill_version_id: string;
          traces: string;
        }>(
          `SELECT refund_version AS skill_version_id, count() AS traces FROM (
            SELECT project_id, trace_id,
              anyIf(skill_version_id, skill_id = {skill:String}) AS refund_version,
              countIf(skill_id != {skill:String}) AS others
            FROM ${verifiedLoads}
            GROUP BY project_id, trace_id
            HAVING countIf(skill_id = {skill:String}) > 0)
          WHERE others = 0
          GROUP BY refund_version ORDER BY refund_version`,
          { skill: skillId },
        );
        expect(
          Object.fromEntries(
            single.map((row) => [row.skill_version_id, Number(row.traces)]),
          ),
        ).toEqual({ [s.refund.version.id]: ALONE_BEFORE, [v2.id]: ALONE_AFTER });

        // The browser part: in through the sign-in page, then only what a
        // customer does.
        await signInThroughPage(page, actor);

        // ProductionMoveCard.jsx: the card root carries data-card="move" and
        // the attribution section data-section="attribution".
        const card = page.locator('[data-card="move"]');
        const section = card.locator('[data-section="attribution"]');
        // Scoped to the nav landmarks, as hub.spec.ts opens its item, so a
        // link in page content named Skills cannot match.
        const navSkills = page
          .getByRole("navigation")
          .getByRole("link", { name: NAV_SKILLS, exact: true });
        // signInThroughPage returns as soon as the URL leaves /auth/; the app
        // shell's first paint is its own UI_READY step (e2e/README.md).
        await test.step(
          "the app opens after sign-in with the sidebar Skills link",
          async () => {
            await expect(navSkills).toBeVisible({ timeout: UI_READY });
          },
          { timeout: UI_READY },
        );
        await test.step(
          "open the Skills library from the sidebar",
          async () => {
            await navSkills.click({ timeout: UI_READY });
            await expect(
              page.getByRole("heading", { name: LIBRARY_TITLE, exact: true }),
            ).toBeVisible({ timeout: UI_READY });
          },
          { timeout: UI_READY },
        );

        await test.step(
          "find refund in the library and open it",
          async () => {
            // The worker's actor keeps its library across tests, so search by
            // name to keep refund on the first page.
            await page
              .getByRole("textbox", { name: SEARCH_SKILLS, exact: true })
              .fill(s.refund.name);
            await page
              .getByRole("link", { name: s.refund.name, exact: true })
              .click({ timeout: UI_READY });
            await expect(
              page.getByRole("tablist", { name: DETAIL_TABS, exact: true }),
            ).toBeVisible({ timeout: UI_READY });
          },
          { timeout: UI_READY },
        );

        await test.step(
          "open the move card on the Runtime tab",
          async () => {
            // RuntimeTab.jsx: without a move in the URL the card shows the
            // runtime read's latest production move (runtime_api.py), refund's
            // v1 to v2 move made above; the title below names it.
            await page
              .getByRole("tablist", { name: DETAIL_TABS, exact: true })
              .getByRole("tab", { name: RUNTIME_TAB, exact: true })
              .click({ timeout: UI_READY });
            await expect(
              card.getByRole("heading", { name: moveTitle(1, 2) }),
            ).toBeVisible({ timeout: UI_READY });
            await expect(
              section.getByText(ATTRIBUTION_TITLE, { exact: true }),
            ).toBeVisible({ timeout: UI_READY });
          },
          { timeout: UI_READY },
        );

        await test.step(
          "read the counts and the changed co-loaded skill",
          async () => {
            await expect(
              section.locator('[data-line="attribution-counts"]'),
            ).toHaveText(
              attributionCounts(
                { traces: beforeTraces, multi: BOTH_BEFORE },
                { traces: afterTraces, multi: BOTH_AFTER },
              ),
            );
            await expect(
              section.locator('[data-line="attribution-unrecognized"]'),
            ).toHaveCount(0);
            const list = section.getByRole("list", {
              name: CO_LOADED,
              exact: true,
            });
            await expect(list.getByRole("listitem")).toHaveCount(1);
            const tone = list
              .getByRole("listitem")
              .filter({ hasText: s.tone.name });
            await expect(tone).toHaveAttribute("data-changed", "true");
            await expect(
              tone.getByText(CO_LOADED_CHANGED, { exact: true }),
            ).toBeVisible();
            await expect(tone).toContainText(
              coLoadedLine(1, 2, BOTH_BEFORE, BOTH_AFTER),
            );
            await expect(
              tone.getByRole("link", { name: s.tone.name, exact: true }),
            ).toHaveAttribute(
              "href",
              `/dashboard/skills/${s.tone.id}?tab=runtime`,
            );
            await expect(list).not.toContainText(s.refund.name);
          },
          { timeout: UI_READY },
        );

        await test.step(
          "read the Only this skill table",
          async () => {
            const table = section.getByRole("table", {
              name: ONLY_THIS_SKILL,
              exact: true,
            });
            await expect(table).toBeVisible();
            await expect(
              section.locator('[data-line="only-this-skill-agents"]'),
            ).toHaveText(ONE_AGENT_BOTH_SIDES);
            await expect(
              table.getByRole("link", {
                name: tracesLink("before"),
                exact: true,
              }),
            ).toHaveText(String(ALONE_BEFORE));
            await expect(
              table.getByRole("link", {
                name: tracesLink("after"),
                exact: true,
              }),
            ).toHaveText(String(ALONE_AFTER));
            await info.attach("move-card--attribution", {
              body: await section.screenshot({ animations: "disabled" }),
              contentType: "image/png",
            });
          },
          { timeout: UI_READY },
        );
      } finally {
        await s.revoke();
      }
    } finally {
      await http.dispose();
    }
  },
);
