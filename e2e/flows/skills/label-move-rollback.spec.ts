import { randomUUID } from "node:crypto";
import type { Locator } from "@playwright/test";
import { test, expect } from "../../lib/scope-actors";
import { createTraceScenario } from "../../lib/skill-trace-scenario";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

// futureagi/model_hub/urls_skills_hub.py: skills-label-rollback and
// skills-label-rollback-receipt are mounted under this prefix.
const SKILLS = "/model-hub/skills/";
// frontend/src/sections/skills/runtime/RollbackDialog.jsx:RollbackForm rolls
// back move.label || "production"; the move card is the production move.
const LABEL = "production";
// frontend/src/sections/skills/runtime/runtimeCopy.js:MIN_TRACES is 30 on each
// side of the move for one agent; SKILLS-E2E-111 seeds the same 32.
const REQUESTS_PER_SIDE = 32;
// futureagi/model_hub/models/skills_hub.py:default_protected_labels.
const DEFAULT_PROTECTED = ["production"];
// frontend/src/sections/skills/runtime/runtimeCopy.js:VERDICT_TEXT.worse_so_far.
const WORSE_SO_FAR = "Worse so far after the move";
// runtimeCopy.js:moveTitle with label "production".
const moveTitle = (from: number, to: number) =>
  new RegExp(
    `^Production moved from v${from} to v${to} · \\d+ hours each side$`,
  );
// runtimeCopy.js:rollBackTo and requestRollbackTo.
const rollBackTo = (version: number) => `Roll back to v${version}`;
const requestRollbackTo = (version: number) =>
  `Request rollback to v${version}`;
// runtimeCopy.js:ROLLBACK_TITLE.
const ROLLBACK_TITLE = "Roll back this move";
// runtimeCopy.js:rollbackSummary with label "production".
const rollbackSummary = (from: number, to: number) =>
  `Production points to v${from}. Rolling back points it to v${to} again.`;
// RollbackDialog.jsx:VersionLine with runtimeCopy.js:ROLLBACK_NOW and
// ROLLBACK_AFTER.
const nowLine = (version: number) => `Now: v${version}`;
const afterLine = (version: number) => `After rollback: v${version}`;
// runtimeCopy.js:rollbackProtectedNote("production").
const PROTECTED_NOTE =
  "Production is protected. This sends a rollback request: production moves only after another reviewer approves it and an admin releases it.";
// runtimeCopy.js:ROLLBACK_REVIEWER_LABEL and ROLLBACK_NOTE_LABEL.
const REVIEWER_LABEL = "Reviewer";
const NOTE_LABEL = "Note (optional)";
// frontend/src/sections/skills/components/PeoplePicker.jsx: the empty choice
// listed before the reviewers.
const NO_REVIEWER = "Choose an authorized reviewer";
// runtimeCopy.js:rollbackRequested and ROLLBACK_OPEN_REQUEST.
const rollbackRequested = (reviewer: string) =>
  `Rollback requested from ${reviewer}. Nothing moves until it is approved and released.`;
const OPEN_REQUEST = "Open request";
// frontend/src/routes/paths.js:dashboard.skills.reviews, as RollbackDialog.jsx
// links it.
const reviewsHref = (requestId: string) =>
  `/dashboard/skills/reviews?request=${encodeURIComponent(requestId)}`;
// runtimeCopy.js:rolledBack with label "production".
const rolledBack = (version: number) =>
  `Production now points to v${version}.`;
// runtimeCopy.js:PRODUCTION_ROW, the Loaded by badge on the version that
// production points to.
const PRODUCTION_NOW = "production now";
// runtimeCopy.js:CONSEQUENCE_TEXT and consequenceText: what a recorded outcome reads as.
const CONSEQUENCE_TEXT: Record<string, string> = {
  regressed: "Recorded: worse after the move",
  held: "Recorded: held after the move",
  insufficient_evidence: "Recorded: not enough traces to judge the move",
};
type ConsequenceRow = { outcome: string | null; window_complete: boolean };
const recordedText = (row: ConsequenceRow) =>
  row.outcome === "regressed" && !row.window_complete
    ? `${CONSEQUENCE_TEXT.regressed}, before its window closed`
    : CONSEQUENCE_TEXT[row.outcome ?? ""];
// One browser action's first-paint budget, as in the observe flows
// (e2e/README.md: UI_READY). setDefaultTimeout covers actions only, so the
// first-paint assertions and each UI step pass it explicitly.
const UI_READY = 60_000;

type LabelRow = { name: string; version: number };
type HistoryRow = {
  event_id: string;
  label: string;
  from_version: number | null;
  to_version: number | null;
};
type Protection = {
  protected_label_names: string[];
  release_revision: number;
};

test(
  "SKILLS-E2E-120: an operator rolls back a production label move in one step from the Runtime card",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SKILLS-E2E-120",
      area: "skills",
      userGoal:
        "Undo a production move that made things worse from the skill's Runtime card: as a request for review while production is protected, and in one step once it is not",
      steps: [
        "publish v1 and v2 of a skill, serve 32 v1 requests, move production to v2 and serve 32 failing v2 requests",
        "open the skill's Runtime tab and read the move card: worse so far after the move, and the recorded outcome only once the scheduled job has written one",
        "with production protected, open the rollback from the card and send the rollback request it offers to the chosen reviewer",
        "unprotect production, reopen the rollback, read the v2 to v1 preview and confirm it with a note",
        "see production back on v1 on the Runtime tab",
      ],
      backendChecks: [
        "the move is enrolled for a recorded outcome, and the rollback preview, the card and the dialog show a recorded consequence exactly when its row holds one",
        "the protected rollback creates a pending release request for the chosen reviewer under its operation key, and production stays on v2 with no new label event",
        "a send carrying the release revision from before the policy change is refused with 409 release_conflict and writes no label event",
        "the confirmed rollback writes exactly one label event, v2 to v1 by the operator with the typed note, and the labels API points production at v1",
        "an exact repeat with the same Idempotency-Key replays the same event without a new one, and a fresh send of the same rollback is refused as rollback_stale",
      ],
    }),
  },
  async ({ scopeActors, browser, request, scopeProbe: probe }) => {
    // Scenario setup 60 s + two SDK emits of up to 90 s each + trace wait
    // 45 s, then five UI steps of up to UI_READY (60 s) each, with headroom
    // for the API and database checks between them.
    test.setTimeout(660_000);
    const operator = scopeActors.ownerA;
    const reviewer = scopeActors.member;
    // lib/scope-actors.ts:ScopeActors.provision creates owner A first; its
    // TestActor carries the org keys the SDK emits with.
    const s = await createTraceScenario(scopeActors.owners[0], request);
    const suffix = randomUUID().slice(0, 8);
    const note = `e2e rollback ${suffix}: failed requests rose after v2`;
    try {
      const skillId = s.refund.id;
      const v1 = s.refund.version;
      const rollbackPath = `${skillId}/labels/${LABEL}/rollback/`;
      const production = async () =>
        ((await s.call("GET", `${skillId}/labels/`)) as LabelRow[]).find(
          (row) => row.name === LABEL,
        )?.version;
      const labelEvents = async () =>
        (
          await probe.pg<{ count: number }>(
            "SELECT count(*)::int AS count FROM model_hub_hubskilllabelevent WHERE skill_id = $1 AND label = $2",
            [skillId, LABEL],
          )
        )[0].count;
      // A keyed send as the operator that keeps the real status of a refusal.
      const sendRollback = async (key: string, body: unknown) => {
        const response = await request.fetch(
          `${E2E.apiUrl}${SKILLS}${rollbackPath}`,
          {
            method: "POST",
            data: body,
            headers: {
              ...scopeActors.headers(operator),
              "Idempotency-Key": key,
            },
          },
        );
        return { status: response.status(), body: await response.json() };
      };

      // The app asks for whatever production points to, so it follows the move.
      const app = s.agent("support", [s.refund], false);
      app.skills[0].selector = { label: LABEL };
      s.emit("python", [app], { requests: REQUESTS_PER_SIDE });
      const v2 = await s.publishV2();
      const before = (await s.call("GET", `${skillId}/`)) as {
        release_revision: number;
      };
      const moved = (await s.call("PUT", `${skillId}/labels/${LABEL}/`, {
        version: 2,
        expected_version: 1,
        expected_release_revision: before.release_revision,
        note: `e2e move ${suffix}`,
      })) as LabelRow;
      expect(moved.version).toBe(2);
      expect(await production()).toBe(2);
      const history = (await s.call(
        "GET",
        `${skillId}/labels/history/?label=${LABEL}`,
      )) as { results: HistoryRow[] };
      const moves = history.results.filter(
        (row) => row.from_version === 1 && row.to_version === 2,
      );
      expect(moves).toHaveLength(1);
      const moveId = moves[0].event_id;
      s.emit("python", [app], {
        requests: REQUESTS_PER_SIDE,
        failedRequest: true,
      });
      // Runtime pins its window at mount; wait for every request first.
      await s.waitForTraces(2 * REQUESTS_PER_SIDE);

      // consequences.py:enrol_move_locked enrols a production move; only the
      // scheduled job writes its outcome. That job is on in both E2E overlays
      // (e2e/README.md: record-skill-label-consequences, every 900 s, and
      // SKILLS-E2E-154 starts it on demand), and with 32 requests a side this
      // move can settle early as regressed at any point of the flow. A settled
      // outcome is never rewritten, so each check below reads the row before
      // the read it judges: a row settled before must show; a consequence shown
      // must match the row.
      const consequenceRow = async (): Promise<ConsequenceRow> => {
        const rows = await probe.pg<ConsequenceRow>(
          "SELECT outcome, window_complete FROM model_hub_hubskilllabelconsequence WHERE label_event_id = $1",
          [moveId],
        );
        expect(rows, "the move is enrolled for a recorded outcome").toHaveLength(1);
        return rows[0];
      };
      // A preview read taken after `before` was read.
      const expectPreviewConsequence = async (
        before: ConsequenceRow,
        preview: { consequence: { outcome: string } | null },
      ) => {
        if (before.outcome !== null) {
          expect(preview.consequence?.outcome).toBe(before.outcome);
        } else if (preview.consequence !== null) {
          expect((await consequenceRow()).outcome).toBe(preview.consequence.outcome);
        }
      };
      // A consequence line rendered from reads taken after `before` was read.
      const expectConsequenceLine = async (
        line: Locator,
        before: ConsequenceRow,
      ) => {
        if (before.outcome !== null) {
          await expect(line).toHaveText(recordedText(before), { timeout: UI_READY });
        } else if ((await line.count()) > 0) {
          await expect(line).toHaveText(recordedText(await consequenceRow()));
        }
      };
      await consequenceRow();
      const protection = (await s.call(
        "GET",
        `${skillId}/label-protection/`,
      )) as Protection;
      expect(protection.protected_label_names).toEqual(DEFAULT_PROTECTED);
      const beforeProtectedPreview = await consequenceRow();
      const protectedPreview = await s.call("GET", `${rollbackPath}?event_id=${moveId}`);
      expect(protectedPreview).toMatchObject({
        event_id: moveId,
        label: LABEL,
        is_protected: true,
        path: "release_request",
        from: { version: 2, version_id: v2.id, digest: v2.digest },
        to: { version: 1, version_id: v1.id, digest: v1.digest },
        expected_version: 2,
        can_rollback: true,
        reason: null,
      });
      await expectPreviewConsequence(beforeProtectedPreview, protectedPreview);
      // r3/release_options.py:release_options, the list the dialog's picker reads.
      const options = (await s.call(
        "GET",
        `release-requests/options/?resource_id=${skillId}&kind=skill&candidate_version_id=${v1.id}`,
      )) as { recipients: { id: string; name: string }[] };
      const chosen = options.recipients.find(
        (person) => String(person.id) === reviewer.userId,
      );
      if (!chosen) throw new Error("the member is not an eligible reviewer");

      const context = await scopeActors.openContext(browser, operator);
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      // ProductionMoveCard.jsx: the card root carries data-card="move".
      const card = page.locator('[data-card="move"]');
      const dialog = page
        .getByRole("dialog")
        .filter({ hasText: ROLLBACK_TITLE });
      // LoadedByTable.jsx: one data-row="version" row per loaded version.
      const versionRow = (version: number) =>
        page
          .locator('tr[data-row="version"]')
          .filter({ has: page.getByText(`v${version}`, { exact: true }) });
      const productionBadge = (version: number) =>
        versionRow(version).getByText(PRODUCTION_NOW, { exact: true });
      const rollbackSent = () =>
        page.waitForResponse(
          (res) =>
            res.url().endsWith(`${SKILLS}${rollbackPath}`) &&
            res.request().method() === "POST",
        );
      const openRollback = async () => {
        const before = await consequenceRow();
        await card
          .getByRole("button", { name: rollBackTo(1), exact: true })
          .click();
        await expect(
          dialog,
          "the card opens the rollback inline only when the generated API contract lists /model-hub/skills/{skill_id}/labels/{label}/rollback/",
        ).toBeVisible({ timeout: UI_READY });
        // The preview is read when the dialog opens.
        await expect(
          dialog.getByText(rollbackSummary(2, 1), { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          dialog.getByText(nowLine(2), { exact: true }),
        ).toBeVisible();
        await expect(
          dialog.getByText(afterLine(1), { exact: true }),
        ).toBeVisible();
        await expectConsequenceLine(
          dialog.locator('[data-line="consequence"]'),
          before,
        );
      };

      await test.step(
        "read the move card and any recorded outcome",
        async () => {
          const beforeCard = await consequenceRow();
          await page.goto(`/dashboard/skills/${skillId}?tab=runtime`);
          await expect(
            card.getByRole("heading", { name: moveTitle(1, 2) }),
          ).toBeVisible({ timeout: UI_READY });
          await expect(
            card.getByText(WORSE_SO_FAR, { exact: true }),
          ).toBeVisible({ timeout: UI_READY });
          await expectConsequenceLine(
            card.locator('[data-line="consequence"]'),
            beforeCard,
          );
          await expect(productionBadge(2)).toBeVisible({ timeout: UI_READY });
          await expect(productionBadge(1)).toHaveCount(0);
        },
        { timeout: UI_READY },
      );

      const eventsAtRequest = await labelEvents();
      let requestId = "";
      let requestKey = "";
      await test.step(
        "send the protected rollback for review",
        async () => {
          await openRollback();
          await expect(
            dialog.getByText(PROTECTED_NOTE, { exact: true }),
          ).toBeVisible();
          await expect(
            dialog.getByLabel(NOTE_LABEL, { exact: true }),
          ).toHaveCount(0);
          const picker = dialog.getByRole("combobox", {
            name: REVIEWER_LABEL,
            exact: true,
          });
          // The picker is enabled once the release options are read.
          await expect(picker).toBeEnabled({ timeout: UI_READY });
          await picker.click();
          await expect(page.getByRole("option")).toHaveText([
            NO_REVIEWER,
            ...options.recipients.map((person) => person.name),
          ]);
          await page
            .getByRole("option", { name: chosen.name, exact: true })
            .click();
          const submit = dialog.getByRole("button", {
            name: requestRollbackTo(1),
            exact: true,
          });
          await expect(submit).toBeEnabled();
          const sent = rollbackSent();
          await submit.click();
          const response = await sent;
          expect(response.status()).toBe(201);
          const result = (await response.json()).result;
          expect(result.path).toBe("release_request");
          expect(result.request.status).toBe("pending");
          requestId = result.request.id;
          requestKey = response.request().headers()["idempotency-key"];
          expect(requestKey).toMatch(/^[0-9a-f-]{36}$/);
          await expect(
            dialog.getByText(rollbackRequested(chosen.name), { exact: true }),
          ).toBeVisible();
          await expect(
            dialog.getByRole("link", { name: OPEN_REQUEST, exact: true }),
          ).toHaveAttribute("href", reviewsHref(requestId));
          await page.keyboard.press("Escape");
          await expect(dialog).toHaveCount(0);
        },
        { timeout: UI_READY },
      );
      expect(await production()).toBe(2);
      expect(await labelEvents()).toBe(eventsAtRequest);
      expect(
        await s.call("GET", `${rollbackPath}receipts/${requestKey}/`),
      ).toMatchObject({
        path: "release_request",
        operation_key: requestKey,
        rolled_back_event_id: moveId,
        request: { id: requestId, status: "pending" },
        recipient_ids: [reviewer.userId],
      });

      // The direct path needs production unprotected for this skill
      // (rollback.py:_is_protected); the owner changes the policy.
      const current = (await s.call(
        "GET",
        `${skillId}/label-protection/`,
      )) as Protection;
      const unprotected = (await s.call(
        "PUT",
        `${skillId}/label-protection/`,
        {
          protected_label_names: [],
          expected_release_revision: current.release_revision,
        },
      )) as Protection;
      expect(unprotected.protected_label_names).toEqual([]);
      expect(unprotected.release_revision).toBeGreaterThan(
        current.release_revision,
      );
      const beforeOpenPreview = await consequenceRow();
      const openPreview = await s.call("GET", `${rollbackPath}?event_id=${moveId}`);
      expect(openPreview).toMatchObject({
        is_protected: false,
        path: "label_move",
        expected_version: 2,
        release_revision: unprotected.release_revision,
        can_rollback: true,
        release: null,
      });
      await expectPreviewConsequence(beforeOpenPreview, openPreview);

      const eventsBefore = await labelEvents();
      // v11/governance.py:_check_revision refuses the revision from before the
      // policy change.
      const stale = await sendRollback(randomUUID(), {
        event_id: moveId,
        expected_version: 2,
        expected_release_revision: current.release_revision,
        expected_digest: v1.digest,
      });
      expect([stale.status, stale.body.code]).toEqual([
        409,
        "release_conflict",
      ]);
      expect(await labelEvents()).toBe(eventsBefore);
      expect(await production()).toBe(2);

      let sentKey = "";
      let sentBody: unknown;
      let rollbackEventId = "";
      await test.step(
        "reload the Runtime tab after the policy change",
        async () => {
          await page.reload();
          await expect(
            card.getByRole("heading", { name: moveTitle(1, 2) }),
          ).toBeVisible({ timeout: UI_READY });
        },
        { timeout: UI_READY },
      );

      await test.step(
        "roll back in one step from the card",
        async () => {
          await openRollback();
          await expect(
            dialog.getByText(PROTECTED_NOTE, { exact: true }),
          ).toHaveCount(0);
          await expect(
            dialog.getByRole("combobox", { name: REVIEWER_LABEL, exact: true }),
          ).toHaveCount(0);
          await dialog.getByLabel(NOTE_LABEL, { exact: true }).fill(note);
          const confirm = dialog.getByRole("button", {
            name: rollBackTo(1),
            exact: true,
          });
          await expect(confirm).toBeEnabled();
          const sent = rollbackSent();
          await confirm.click();
          const response = await sent;
          expect(response.status()).toBe(200);
          const result = (await response.json()).result;
          expect(result.path).toBe("label_move");
          expect(result.label).toMatchObject({ name: LABEL, version: 1 });
          rollbackEventId = result.event_id;
          sentKey = response.request().headers()["idempotency-key"];
          sentBody = response.request().postDataJSON();
          // frontend/src/api/skills/rollback.js:rollbackInput builds the body
          // from the reviewed preview.
          expect(sentBody).toEqual({
            event_id: moveId,
            expected_version: 2,
            expected_release_revision: unprotected.release_revision,
            expected_digest: v1.digest,
            note,
          });
          await expect(
            page.getByText(rolledBack(1), { exact: true }),
          ).toBeVisible();
          await expect(dialog).toHaveCount(0);
        },
        { timeout: UI_READY },
      );

      await test.step(
        "see production back on v1",
        async () => {
          // The tab's latest production move is now the rollback itself; the
          // card and the Loaded by table refetch after the rollback.
          await expect(
            card.getByRole("heading", { name: moveTitle(2, 1) }),
          ).toBeVisible({ timeout: UI_READY });
          await expect(productionBadge(1)).toBeVisible({ timeout: UI_READY });
          await expect(productionBadge(2)).toHaveCount(0);
        },
        { timeout: UI_READY },
      );

      expect(await production()).toBe(1);
      expect(await labelEvents()).toBe(eventsBefore + 1);
      expect(
        await probe.pg(
          "SELECT from_version, to_version, actor_id::text AS actor_id, note FROM model_hub_hubskilllabelevent WHERE id = $1 AND skill_id = $2",
          [rollbackEventId, skillId],
        ),
      ).toEqual([
        { from_version: 2, to_version: 1, actor_id: operator.userId, note },
      ]);

      // An exact repeat replays the recorded move; a replay omits the label.
      const replay = await sendRollback(sentKey, sentBody);
      expect(replay.status).toBe(200);
      expect(replay.body.result).toEqual({
        path: "label_move",
        event_id: rollbackEventId,
      });
      expect(await labelEvents()).toBe(eventsBefore + 1);
      expect(
        await s.call("GET", `${rollbackPath}receipts/${sentKey}/`),
      ).toMatchObject({
        path: "label_move",
        operation_key: sentKey,
        rolled_back_event_id: moveId,
        event_id: rollbackEventId,
      });

      // The same rollback under a new key is a new send, and the move it
      // undoes is no longer the label's latest (rollback.py:_rollback_target).
      const again = await sendRollback(randomUUID(), sentBody);
      expect([again.status, again.body.code]).toEqual([409, "rollback_stale"]);
      expect(await labelEvents()).toBe(eventsBefore + 1);
      expect(await production()).toBe(1);
    } finally {
      await s.revoke();
    }
  },
);
