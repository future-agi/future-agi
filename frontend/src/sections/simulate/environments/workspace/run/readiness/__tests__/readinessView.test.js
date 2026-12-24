import { describe, expect, it } from "vitest";
import { fixEndCard, isAgentFix, readinessView } from "../readinessView";

const report = (rows, validation = { state: "ready" }) => ({
  validation,
  answer: { kind: "blocked" },
  pairing: { evidence: "pair_certificate" },
  areas: [{ id: "tool_binding", rows: rows.map((row) => row.id) }],
  rows,
});

describe("readinessView", () => {
  it("reads an area as its worst counted row, leaving out rows nothing measures or touches", () => {
    const view = readinessView(
      report([
        { id: "browser", status: "untested", measured: false },
        {
          id: "tool_routing",
          status: "blocked",
          measured: true,
          affected: { count: 3 },
        },
      ]),
    );
    expect(view.open).toEqual([
      expect.objectContaining({
        area: "tool_binding",
        status: "blocked",
        rowId: "tool_routing",
        affected: 3,
      }),
    ]);
    expect(view.holdsRun).toBe(false);
  });

  it("leaves out a blocked row that blocks none of the picked scenarios", () => {
    const row = { id: "tool_routing", status: "blocked", measured: true };
    const view = (affected) => readinessView(report([{ ...row, affected }]));
    expect(view({ count: 0 }).open).toEqual([]);
    expect(view({ count: 1 }).open).toHaveLength(1);
  });

  it("holds the run only while the pair is checked or after its check failed", () => {
    const held = (state) => readinessView(report([], { state })).holdsRun;
    expect(held("validating")).toBe(true);
    expect(held("failed")).toBe(true);
    expect(held("check_unavailable")).toBe(false);
    expect(held("ready")).toBe(false);
  });

  describe("a failed check that names no row", () => {
    const fix = {
      type: "pair_failed",
      action: "Re-check these versions",
      recheck: { scope: "pair", method: "POST", path: "/x/" },
    };
    const failed = (error, rows = [], extra = {}) =>
      readinessView({
        ...report(rows, {
          state: "failed",
          finished_at: "2026-12-01T10:00:00Z",
          error,
        }),
        selection: { requested: 7 },
        ...extra,
      });
    const row = {
      id: "tool_routing",
      status: "blocked",
      measured: true,
      affected: { count: 2 },
    };

    it("is one blocked line with the server's fix, ahead of the rows", () => {
      const view = failed({ reason: "the agent did not pass", fix }, [row]);
      expect(view.open.map((line) => line.area)).toEqual([
        "pair_check",
        "tool_binding",
      ]);
      expect(view.open[0]).toMatchObject({
        status: "blocked",
        reason: "The agent did not pass",
        checkedAt: "2026-12-01T10:00:00Z",
        affected: 7,
        fix,
      });
      expect(view.stateReason).toBeNull();
      expect(view.holdsRun).toBe(true);
    });

    it("needs the person while the server groups fixes", () => {
      const { groups } = failed({ reason: "r", fix }, [], { fix_groups: {} });
      expect(groups.needs_you.map((line) => line.area)).toEqual(["pair_check"]);
      expect(groups.recheck).toEqual([]);
    });

    it("adds no line without a fix from the server, or once the check runs again", () => {
      const named = failed({ reason: "it failed" }, [row]);
      expect(named.open.map((line) => line.area)).toEqual(["tool_binding"]);
      expect(named.stateReason).toBe("it failed");
      const again = report([], { state: "validating", error: { fix } });
      expect(readinessView(again).open).toEqual([]);
    });
  });

  it("keeps the row that names what failed the check, though it blocks none of the picked scenarios", () => {
    const row = {
      id: "tool_routing",
      status: "blocked",
      measured: true,
      affected: { count: 0 },
      fix: { type: "tool_routing", action: "Point issue_refund" },
      targets: [{ kind: "action", name: "issue_refund", result: "failed" }],
    };
    const failed = (failed_actions) => ({
      state: "failed",
      error: { reason: "r", failed_actions },
    });
    const named = failed([{ action: "issue_refund" }]);
    const open = (rows, validation = named) =>
      readinessView(report(rows, validation)).open;
    const line = expect.objectContaining({
      rowId: "tool_routing",
      fix: row.fix,
    });
    expect(open([row])).toEqual([line]);
    expect(open([row], { ...named, state: "ready" })).toEqual([]);
    const tool = { kind: "tool", name: "issue_refund" };
    expect(open([{ ...row, targets: [tool] }])).toEqual([]);

    // A blocked action the check did not name stops nothing here.
    [undefined, [], ["issue_refund"], [{ action: "other" }]].forEach(
      (actions) => expect(open([row], failed(actions))).toEqual([]),
    );

    // The area reads as the named row, though another blocked row of it comes first.
    const discovery = {
      id: "tool_discovery",
      status: "blocked",
      measured: true,
      affected: { count: 2 },
    };
    expect(open([discovery, row])).toEqual([line]);
    expect(open([discovery, row], failed([]))).toEqual([
      expect.objectContaining({ rowId: "tool_discovery" }),
    ]);
  });

  it("sends fixes made on the agent to its versions", () => {
    expect(isAgentFix({ category: "agent_version" })).toBe(true);
    expect(isAgentFix({ type: "preflight" })).toBe(true);
    expect(isAgentFix({ type: "recheck", category: "recheck" })).toBe(false);
  });

  it("counts every scenario nothing can grade, past the ones the report lists", () => {
    const { grading } = readinessView({
      selection: {
        requested: 1103,
        grading: { gradable: 3, not_gradable: [{ key: "a" }], truncated: true },
      },
    });
    expect(grading).toEqual({ gradable: 3, notGradable: 1100 });
  });

  describe("while the server offers Fix", () => {
    const row = (id, status, extra = {}) => ({
      id,
      area: id,
      status,
      measured: true,
      reason: `${id} is ${status}`,
      affected: { count: 1 },
      ...extra,
    });
    const offered = (...rows) =>
      readinessView({
        fix_groups: {},
        areas: rows.map((one) => ({ id: one.id, rows: [one.id] })),
        rows,
      });
    const areas = (lines) => lines.map((line) => line.area);

    it("groups lines by who fixes them, and not while it doesn't", () => {
      const rows = [
        row("start", "blocked", { fix_group: "needs_you" }),
        row("state", "blocked", { fix_group: "builder" }),
        row("reset", "stale", { fix_group: "recheck" }),
      ];
      const { groups } = offered(...rows);
      expect(areas(groups.needs_you)).toEqual(["start"]);
      expect(areas(groups.builder)).toEqual(["state"]);
      expect(areas(groups.recheck)).toEqual(["reset"]);
      expect(readinessView(report(rows)).groups).toBeNull();
    });

    it("keeps a fixed area as a Fixed builder line, and names what a line waits on", () => {
      const view = offered(
        row("start", "blocked"),
        row("state", "supported", { fix_progress: { state: "fixed" } }),
        row("reset", "blocked", {
          fix_group: "builder",
          fix_progress: { state: "waiting_on_other", waiting_on: "start" },
        }),
      );
      const [waiting, fixed] = view.groups.builder;
      expect(waiting.waitingOnArea).toBe("start");
      expect(fixed).toMatchObject({ area: "state", status: "supported" });
      expect(view.ready).toEqual([]);
    });

    it("keeps a line a fix is working on once it blocks none of the picked scenarios", () => {
      const view = offered(
        row("state", "blocked", {
          affected: { count: 0 },
          fix_group: "builder",
          fix_progress: { state: "fixing" },
        }),
      );
      expect(areas(view.groups.builder)).toEqual(["state"]);
    });

    it("notes a line nobody can fix beside the limits, unless it blocks", () => {
      const view = offered(row("cancel", "untested"), row("tool", "blocked"));
      expect(areas(view.limits)).toEqual(["cancel"]);
      expect(areas(view.groups.needs_you)).toEqual(["tool"]);
    });
  });
});

describe("fixEndCard", () => {
  const ended = (outcome, extra = {}) => ({
    state: "done",
    outcome,
    ...extra,
  });
  it("says how the fix came out, in the server's words", () => {
    expect(fixEndCard({ state: "fixing", outcome: null })).toBeNull();
    expect(
      fixEndCard(
        ended({ kind: "fixed", fixed: 1, total: 1, message: "Fixed" }),
      ),
    ).toEqual({ text: "Fixed", action: "Review and start run" });
    expect(
      fixEndCard(
        ended({
          kind: "partly_fixed",
          fixed: 1,
          total: 2,
          message: "Fixed 1 of 2",
        }),
      ),
    ).toEqual({ text: "Fixed 1 of 2", action: "Open run plan" });
    expect(
      fixEndCard(
        ended({
          kind: "could_not_fix",
          fixed: 0,
          total: 1,
          message: "The tool has no test route",
        }),
      ).text,
    ).toBe("Couldn't fix. The tool has no test route");
  });

  it("asks to save a fix left in unsaved changes, unless its draft is stale", () => {
    const unsaved = ended({ kind: "unsaved", fixed: 1, total: 1, message: "" });
    expect(fixEndCard(unsaved).text).toBe(
      "The fixes are in unsaved changes. Save them to run them.",
    );
    expect(
      fixEndCard({ ...unsaved, error: { code: "draft_stale", message: "x" } })
        .text,
    ).toBe(
      "These unsaved changes started from an older version. Discard them on the page, or ask chat to make them again.",
    );
  });

  it("deduplicates duplicate row and area ids by keeping the worst status", () => {
    const view = readinessView({
      pairing: { evidence: "pair_certificate" },
      answer: { kind: "blocked" },
      selection: { requested: 2 },
      areas: [
        { id: "start_and_message", status: "blocked", rows: ["start"] },
        { id: "start_and_message", status: "supported", rows: ["start"] },
      ],
      rows: [
        { id: "start", status: "supported", measured: true },
        {
          id: "start",
          status: "blocked",
          measured: true,
          reason: "No start command",
          affected: { count: 2 },
        },
      ],
    });
    expect(view.open).toHaveLength(1);
    expect(view.open[0].rowId).toBe("start");
    expect(view.open[0].status).toBe("blocked");
  });
});
