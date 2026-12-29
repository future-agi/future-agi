import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";

// The report the server answered, and what the buttons asked for.
let report;
let recheckResult = {};
let fixPending = false;
let cases = [];
const recheck = vi.fn();
const reset = vi.fn();
const retryAgent = vi.fn();
const saveCredentials = vi.fn();
let agentVersions = [];
let fixRun = null;
let canEdit = true;
const resetFix = vi.fn();
const startFix = vi.fn();

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/simulate-environments/readiness", () => ({
  useRecheck: () => ({ mutate: recheck, reset, ...recheckResult }),
  usePatchRunPlanBlocker: () => ({
    mutate: vi.fn(),
    isPending: false,
    reset: vi.fn(),
  }),
  useReadinessCases: (envId, { enabled }) => ({
    data: enabled
      ? cases.map((name, at) => ({ key: `k${at}`, name }))
      : undefined,
  }),
}));
vi.mock("src/api/simulate-environments/versions", async (importOriginal) => ({
  ...(await importOriginal()),
  useRetryAgentVersion: () => ({ mutate: retryAgent, reset }),
  useEnvironmentVersions: () => ({ data: { agent: agentVersions } }),
  useChangeCredentials: () => ({
    mutate: saveCredentials,
    isPending: false,
    reset: vi.fn(),
  }),
}));

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({ mutate: vi.fn(), reset: vi.fn() }),
  }),
);

vi.mock("src/api/simulate-environments/readinessFix", () => ({
  fixIsActive: (run) => Boolean(run?.active),
  useFixRun: () => ({ data: fixRun }),
  useStartGroupFix: () => ({
    mutate: startFix,
    isPending: fixPending,
    reset: resetFix,
  }),
}));

vi.mock("../../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit, canRun: true }),
}));

const { default: ReadyToRunSection } = await import("../ReadyToRunSection");
const { readinessView } = await import("../readinessView");

// As the run plan renders it: it owns the report.
function Section({ error, refetch, ...props }) {
  return (
    <ReadyToRunSection
      envId="env-1"
      picks={{}}
      readiness={{
        data: error ? undefined : report,
        isError: !!error,
        error,
        refetch,
      }}
      view={error ? null : readinessView(report)}
      {...props}
    />
  );
}
Section.propTypes = { error: PropTypes.object, refetch: PropTypes.func };
const details = (name = /^Details for/) => screen.getByRole("button", { name });

const blockedReport = (recheckScope) => ({
  pairing: {
    evidence: "build_certificate",
    agent_version: { id: "agent-v2", label: "v2" },
  },
  validation: { state: "not_run", error: null },
  answer: { kind: "blocked" },
  areas: [{ id: "tool_binding", status: "blocked", rows: ["tool_routing"] }],
  rows: [
    {
      id: "tool_routing",
      status: "blocked",
      measured: true,
      reason: "issue_refund still reaches production",
      affected: { count: 4, of: 10, keys: [] },
      fix: {
        action: "Point issue_refund at the test world",
        would: "issue_refund lands in the test world",
        recheck: { scope: recheckScope, method: "POST", path: "/x/" },
      },
    },
  ],
  selection: { requested: 10, eligible: 6, blocked: 4, stale: 0, untested: 0 },
});

// A report from a server that supports fixes: a line for the user and one
// the builder chat can fix.
const groupedReport = (progress = null, held = null) => {
  const grouped = blockedReport("pair");
  grouped.areas.push({
    id: "start_and_message",
    status: "blocked",
    rows: ["start"],
  });
  grouped.rows[0] = {
    ...grouped.rows[0],
    area: "tool_binding",
    status: progress?.state === "fixed" ? "supported" : "blocked",
    fix_group: "builder",
    fix_progress: progress,
    fix_action: {
      available: !progress || progress.state === "could_not_fix",
      held,
    },
  };
  grouped.rows.push({
    id: "start",
    area: "start_and_message",
    status: "blocked",
    measured: true,
    reason: "The agent didn't start",
    affected: { count: 2 },
    fix: { type: "preflight", action: "Add the key", recheck: null },
    fix_group: "needs_you",
  });
  grouped.fix_groups = { builder: { rows: [] } };
  return grouped;
};

const picks = { agent: "agent-v2" };

beforeEach(() => {
  recheckResult = {};
  fixPending = false;
  cases = [];
  agentVersions = [];
  fixRun = null;
  canEdit = true;
  vi.clearAllMocks();
});

describe("ReadyToRunSection", () => {
  it("says it waits for a saved version instead of failing", () => {
    render(
      <Section error={{ statusCode: 404, error: "versioning_disabled" }} />,
    );
    expect(screen.getByTestId("ready-to-run-no-versions")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't check/)).toBeNull();
  });

  it("shows nothing for a ready release, which was proved when it was sealed", () => {
    render(
      <Section
        error={{ statusCode: 404, error: "readiness_not_applicable" }}
      />,
    );
    expect(screen.queryByTestId("ready-to-run-no-versions")).toBeNull();
    expect(screen.queryByText(/Couldn't check/)).toBeNull();
  });

  it("says in its row that it couldn't check, with Try again", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    render(<Section error={{ statusCode: 500 }} refetch={refetch} />);
    expect(screen.getByText("Couldn't check")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalled();
  });

  it("asks for picked scenarios when none is picked", () => {
    render(
      <ReadyToRunSection
        envId="env-1"
        picks={{}}
        readiness={{ isLoading: false, isError: false }}
        view={null}
        nothingPicked
      />,
    );
    expect(screen.getByText("Pick scenarios to check")).toBeInTheDocument();
  });

  it("shows a re-check as running from the click, with nothing to press on the last results", () => {
    report = blockedReport("pair");
    recheckResult = { isPending: true };
    const onSendingChange = vi.fn();
    render(<Section onSendingChange={onSendingChange} />);
    expect(screen.getByRole("button", { name: /Checking/ })).toBeDisabled();
    expect(
      screen.getByText(/Checking these versions · runs wait/),
    ).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("button", { name: /^Details for/ })).toBeNull();
    expect(onSendingChange).toHaveBeenLastCalledWith(true);
  });

  it("opens the first blocker by itself, and again for other versions once closed", async () => {
    report = blockedReport("pair");
    const { rerender } = render(<Section picks={picks} />);
    expect(details()).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(details());
    expect(details()).toHaveAttribute("aria-expanded", "false");
    rerender(<Section picks={{ agent: "agent-v3" }} />);
    await waitFor(() =>
      expect(details()).toHaveAttribute("aria-expanded", "true"),
    );
  });

  it("makes the first fix the primary button only while nothing can run", () => {
    report = blockedReport("pair");
    const { rerender } = render(<Section picks={picks} />);
    const fix = () =>
      screen.getByRole("button", { name: "Re-check this pair" });
    expect(fix()).toHaveClass("MuiButton-outlined");
    rerender(<Section picks={picks} runHeld />);
    expect(fix()).toHaveClass("MuiButton-contained");
  });

  it("says in a toast when a check of these picks ends failed", () => {
    report = { ...blockedReport("pair"), validation: { state: "validating" } };
    const { rerender } = render(<Section picks={picks} />);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    report = { ...report, validation: { state: "failed", error: null } };
    rerender(<Section picks={picks} />);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "The check failed. The fix is in Ready to run.",
      { variant: "error" },
    );
  });

  it("explains a refused re-check with the server's words", () => {
    report = blockedReport("pair");
    recheckResult = {
      isError: true,
      error: { message: "Usage limit reached", statusCode: 402 },
    };
    render(<Section picks={picks} />);
    expect(screen.getByText(/Usage limit reached/)).toBeVisible();
  });

  it("says when these versions can't be checked", () => {
    report = blockedReport("pair");
    recheckResult = { data: { validation: { state: "unavailable" } } };
    render(<Section picks={picks} />);
    expect(screen.getByText(/can't be checked/)).toBeVisible();
  });

  it("keeps one fix open at a time", async () => {
    report = blockedReport("pair");
    report.areas.push({ id: "reset", status: "blocked", rows: ["reset"] });
    report.rows.push({
      ...report.rows[0],
      id: "reset",
      reason: "The world did not reset",
      fix: {
        ...report.rows[0].fix,
        action: "Make the world return to its seeded state",
      },
    });
    render(<Section picks={picks} />);

    const [first, second] = screen.getAllByRole("button", {
      name: /^Details for/,
    });
    expect(first).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(second);
    expect(
      screen.getByText("Make the world return to its seeded state"),
    ).toBeVisible();
    await waitFor(() =>
      expect(
        screen.queryByText("Point issue_refund at the test world", {
          exact: false,
        }),
      ).toBeNull(),
    );
  });

  it("calls nothing ready before anything is checked", () => {
    report = {
      pairing: { evidence: "none" },
      validation: { state: "not_run", error: null },
      answer: { kind: "unchecked" },
      areas: [],
      rows: [],
      selection: {
        requested: 3,
        eligible: 0,
        blocked: 0,
        untested: 3,
        grading: { gradable: 0, not_gradable: [] },
      },
    };
    render(<Section picks={picks} />);
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "Not checked yet",
    );
    expect(screen.queryByText(/ready: /i)).toBeNull();
  });

  it("opens a re-check-only line on Fix with its reason and Re-check inside", async () => {
    report = blockedReport("pair");
    report.rows[0].fix = {
      type: "recheck",
      action: "Check this agent with this environment and suite",
      would: "The row reads what this agent does",
      recheck: { scope: "pair", method: "POST", path: "/x/" },
    };
    report.rows[0].consequence = "Check again before trusting these cases";
    report.rows[0].checked_at = new Date().toISOString();
    render(<Section picks={picks} />);

    expect(screen.getByText("Last check")).toBeVisible();
    expect(
      screen.getByText("Check again before trusting these cases"),
    ).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Re-check this pair" }),
    );
    expect(recheck).toHaveBeenCalledWith(picks);
  });

  it("opens a fix with the server's instruction and re-checks the pair", async () => {
    report = blockedReport("pair");
    cases = ["A", "B", "C", "D"];
    render(<Section picks={picks} />);
    expect(screen.getByText("· 1 blocker to fix")).toBeVisible();

    expect(
      screen.getByText("Point issue_refund at the test world"),
    ).toBeVisible();
    // The scenarios this line holds back: the first few, then the rest counted.
    expect(screen.getByText("A, B, C and 1 more")).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Re-check this pair" }),
    );
    expect(recheck).toHaveBeenCalledWith(picks);
  });

  it("counts a failed check that names no row as a blocker, with what to do and a re-check", async () => {
    report = blockedReport("pair");
    report.areas = [];
    report.rows = [];
    report.validation = {
      state: "failed",
      finished_at: null,
      error: {
        reason: "the agent did not pass this environment's checks",
        fix: {
          type: "pair_failed",
          action: "Re-check these versions. If it fails again, rebuild.",
          would: "These versions pass their check together",
          recheck: { scope: "pair", method: "POST", path: "/x/" },
        },
      },
    };
    render(<Section picks={picks} />);
    expect(screen.getByText("· 1 blocker to fix")).toBeVisible();
    expect(screen.getByText("Versions work together")).toBeVisible();
    // The note leaves the reason to the line.
    expect(
      screen.getByText("Last check failed · runs wait until a check passes"),
    ).toBeVisible();
    expect(screen.getByText("10 blocked")).toBeVisible();

    // The only blocker starts open.
    expect(
      screen.getByText("Re-check these versions. If it fails again, rebuild."),
    ).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Re-check this pair" }),
    );
    expect(recheck).toHaveBeenCalledWith(picks);
  });

  it("retries the agent version when the fix is the agent's own startup, holding Run until it reads again", async () => {
    report = blockedReport("agent");
    let reread;
    const refetch = vi.fn(
      () =>
        new Promise((resolve) => {
          reread = resolve;
        }),
    );
    const onSendingChange = vi.fn();
    render(
      <Section
        picks={picks}
        refetch={refetch}
        onSendingChange={onSendingChange}
      />,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Retry the agent's start" }),
    );
    const [args, { onSettled }] = retryAgent.mock.lastCall;
    expect(args).toEqual({ versionId: "agent-v2" });
    expect(recheck).not.toHaveBeenCalled();

    onSettled();
    expect(refetch).toHaveBeenCalled();
    expect(onSendingChange).toHaveBeenLastCalledWith(true);
    reread();
    await waitFor(() =>
      expect(onSendingChange).toHaveBeenLastCalledWith(false),
    );
  });

  it("takes the values the default's start check found missing, in place of Retry, only while Fix is offered", async () => {
    report = blockedReport("agent");
    report.rows[0].fix.type = "preflight";
    report.fix_groups = {};
    agentVersions = [
      {
        id: "agent-v2",
        isDefault: true,
        credentialNames: ["OTHER_KEY"],
        preflightReport: {
          checks: [
            { id: "env", status: "failed", missing: ["RETELL_API_KEY"] },
          ],
        },
      },
    ];
    const onOpenAgentVersions = vi.fn();
    const { rerender } = render(
      <Section onOpenAgentVersions={onOpenAgentVersions} />,
    );

    expect(
      screen.queryByRole("button", { name: "Open agent versions" }),
    ).toBeNull();
    expect(screen.getByLabelText("Name 1")).toHaveValue("RETELL_API_KEY");
    // Only the missing names, fixed: nothing to rename, add or drop.
    expect(screen.getByLabelText("Name 1")).toHaveAttribute("readonly");
    expect(screen.queryByLabelText("Name 2")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Don't change/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Retry the agent's start" }),
    ).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Value 1"), "secret");
    await userEvent.click(
      screen.getByRole("button", { name: "Save and re-check" }),
    );
    expect(saveCredentials).toHaveBeenCalledWith(
      { values: { RETELL_API_KEY: "secret" }, files: undefined },
      expect.anything(),
    );

    report = { ...report, fix_groups: undefined };
    rerender(<Section onOpenAgentVersions={onOpenAgentVersions} />);
    expect(screen.queryByLabelText("Name 1")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Open agent versions" }),
    ).toBeVisible();
  });

  it("shows today's flat list when the server doesn't group fixes", () => {
    report = blockedReport("pair");
    render(<Section picks={picks} />);
    expect(screen.getByRole("button", { name: /^Details for/ })).toBeVisible();
    expect(screen.queryByText("Needs you")).toBeNull();
    expect(screen.queryByText("Builder chat can fix")).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("groups the fixes and sends the ticked builder lines to the chat", async () => {
    report = groupedReport();
    render(<Section />);
    expect(screen.getByText("Needs you")).toBeVisible();
    expect(screen.getByText("Builder chat can fix")).toBeVisible();
    expect(screen.queryByTestId("fix-chat")).toBeNull();
    await userEvent.dblClick(
      screen.getByRole("button", { name: "Fix with builder chat" }),
    );
    expect(startFix).toHaveBeenCalledTimes(1);
    expect(startFix).toHaveBeenCalledWith(
      { group: "builder", rows: ["tool_routing"], picks: {} },
      expect.anything(),
    );
  });

  it("spins the button that sent the fix and holds the line's own until it lands", async () => {
    report = groupedReport();
    const { rerender } = render(<Section />);
    await userEvent.click(
      screen.getByRole("button", {
        name: "Details for Tools wired to the test world",
      }),
    );
    const send = screen.getByRole("button", { name: "Fix with builder chat" });
    await userEvent.click(send);
    fixPending = true;
    rerender(<Section />);
    expect(send).toContainElement(screen.getByRole("progressbar"));
    expect(
      screen.getByRole("button", { name: "Fix just this one" }),
    ).toBeDisabled();
  });

  it("says where a fix saved from these versions put its changes", () => {
    report = groupedReport();
    report.rows[0].fix_action = { available: false, held: null };
    report.rows[0].fix_result = {
      state: "fixed",
      environment: { id: "e3", label: "v3" },
      suite: null,
    };
    render(<Section />);
    expect(screen.getByText("Fixed in environment v3")).toBeVisible();
  });

  it("keeps sending to the chat from a role that can't edit", () => {
    report = groupedReport();
    canEdit = false;
    render(<Section />);
    expect(
      screen.getByRole("button", { name: "Fix with builder chat" }),
    ).toBeDisabled();
    screen
      .getAllByRole("checkbox")
      .forEach((box) => expect(box).toBeDisabled());
  });

  it("sends nothing once every builder line is unticked", async () => {
    report = groupedReport();
    render(<Section />);
    await userEvent.click(
      screen.getByRole("checkbox", {
        name: "Fix tools wired to the test world with the builder chat",
      }),
    );
    expect(
      screen.getByRole("button", { name: "Fix with builder chat" }),
    ).toBeDisabled();
  });

  it("adds ticked lines to a running fix", async () => {
    report = groupedReport();
    fixRun = { state: "fixing", active: true, rows: [] };
    render(<Section />);
    expect(screen.getByRole("button", { name: "Fixing…" })).toBeDisabled();
    await userEvent.click(
      screen.getByRole("checkbox", {
        name: "Select every line the builder chat can fix",
      }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Add to this fix" }),
    );
    expect(startFix).toHaveBeenCalledWith(
      { group: "builder", rows: ["tool_routing"], picks: {} },
      expect.anything(),
    );
  });

  it("re-checks the pair from the re-check group, with no boxes to tick", async () => {
    report = groupedReport();
    report.areas.push({ id: "reset", status: "stale", rows: ["reset_row"] });
    report.rows.push({
      id: "reset_row",
      status: "stale",
      measured: true,
      reason: "Checked with another version",
      fix: { type: "recheck", recheck: { scope: "pair", path: "/x/" } },
      fix_group: "recheck",
    });
    render(<Section picks={picks} />);
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    const [, groupButton] = screen.getAllByRole("button", { name: "Re-check" });
    await userEvent.click(groupButton);
    expect(recheck).toHaveBeenCalledWith(picks);
  });

  it("drops a fix refusal once the fix run moves on", () => {
    report = groupedReport();
    fixRun = { state: "fixing", active: true };
    const { rerender } = render(<Section picks={picks} />);
    resetFix.mockClear();
    fixRun = { state: "done" };
    rerender(<Section picks={picks} />);
    expect(resetFix).toHaveBeenCalled();
  });

  it("points to the builder chat only while a fix runs", () => {
    report = groupedReport();
    fixRun = { state: "fixing", active: true, rows: ["tool_routing"] };
    const { unmount } = render(<Section picks={picks} />);
    expect(screen.getByTestId("fix-chat-note")).toHaveTextContent(
      "Fixing: Tools wired to the test world · follow it in the builder chat",
    );
    unmount();
    fixRun = { state: "done" };
    render(<Section picks={picks} />);
    expect(screen.queryByTestId("fix-chat-note")).toBeNull();
  });

  it.each([
    [
      "unsaved changes",
      "unsaved_changes",
      {},
      "Save or discard the unsaved changes first, then try again.",
    ],
    [
      "non-default picks",
      "fix_needs_defaults",
      picks,
      "Fix works on the default versions. Pick the defaults to fix.",
    ],
  ])("holds sending fixes with %s, and says why", (_, held, picked, why) => {
    report = groupedReport(null, held);
    render(<Section picks={picked} />);
    const send = screen.getByRole("button", {
      name: "Fix with builder chat",
    });
    expect(send).toBeDisabled();
    expect(send).toHaveAccessibleDescription(why);
  });

  it.each([
    ["fixing", "Fixing…", null],
    ["waiting_on_you", "Waiting on you", "Answer the chat's question"],
    ["waiting_on_other", "Waiting on starts and replies", null],
    ["fixed", "Fixed", null],
    [
      "could_not_fix",
      "Couldn't fix",
      "The builder chat couldn't make this change.",
    ],
  ])("shows a %s line as %s", (state, text, message) => {
    report = groupedReport({
      state,
      reason: message ? { code: "x", message } : null,
      waiting_on: state === "waiting_on_other" ? "start" : null,
    });
    render(<Section picks={picks} />);
    expect(screen.getByText(text)).toBeVisible();
    if (message) expect(screen.getByText(message)).toBeVisible();
  });

  it("dedupes Starts and replies (even with preflight fix) and Tools wired to the test world and renders Can't start when blocked", () => {
    report = {
      computed_at: "2026-12-05T00:00:00Z",
      validation: { state: "ready" },
      pairing: { evidence: "pair_certificate", agent_version: { id: "a1" } },
      answer: { kind: "blocked" },
      selection: {
        requested: 4,
        running: 0,
        held_back: { count: 4, keys: [] },
      },
      areas: [
        { id: "start_and_message", status: "blocked", rows: ["start"] },
        {
          id: "tool_binding",
          status: "untested",
          rows: ["tool_discovery", "tool_routing"],
        },
      ],
      rows: [
        {
          id: "start",
          area: "start_and_message",
          status: "blocked",
          measured: true,
          reason: "Agent start-up check failed: Packaging",
          affected: { count: 4 },
          fix: { type: "preflight", action: "Fix packaging" },
        },
        {
          id: "tool_discovery",
          area: "tool_binding",
          status: "untested",
          measured: true,
          reason: "Waits on start",
          affected: { count: 4 },
        },
      ],
    };

    render(
      <Section
        planBlockers={[
          {
            code: "runtime_native_command_missing",
            field: "start_command",
            message: "No start command configured for this agent.",
            fix: "Add the command that starts your agent server, then save and re-check.",
          },
        ]}
        planReadinessLines={[
          {
            check: "start",
            status: "blocked",
            detail: "Missing start command",
          },
          {
            check: "tool_routing",
            status: "untested",
            detail: "Waits on tool_discovery",
          },
          { check: "message", status: "untested", detail: "Waits on start" },
        ]}
      />,
    );

    const readyCard = screen.getByTestId("ready-to-run");
    expect(readyCard).toHaveTextContent("Can't start");
    expect(readyCard).toHaveTextContent("1 blocker to fix");
    expect(readyCard).not.toHaveTextContent("Ready to run");
    expect(screen.getAllByText("Starts and replies")).toHaveLength(1);
    expect(
      screen.queryByText(/Agent start-up check failed/i),
    ).not.toBeInTheDocument();
    expect(screen.getAllByText(/Tools wired to the test world/)).toHaveLength(
      1,
    );
    expect(screen.getByText(/One-turn messages: Untested/)).toBeInTheDocument();
  });

  it("never renders Ready to run while validating when selection.running is 0 or blockers exist", () => {
    report = {
      computed_at: "2026-12-05T00:00:00Z",
      validation: { state: "validating" },
      areas: [],
      rows: [],
      grading: { total: 4, gradable: 4, not_gradable: 0 },
    };

    const { rerender } = render(
      <Section
        selection={{
          running: 0,
          requested: 4,
          held_back: { count: 4 },
        }}
      />,
    );

    const readyCard = screen.getByTestId("ready-to-run");
    expect(readyCard).toHaveTextContent("Can't start");
    expect(readyCard).toHaveTextContent("Checking these versions together…");
    expect(readyCard).not.toHaveTextContent("Ready to run");

    report = {
      ...blockedReport("pair"),
      validation: { state: "validating" },
    };
    rerender(<Section selection={{ running: 2, requested: 4 }} />);
    expect(readyCard).toHaveTextContent("Can't start");
    expect(readyCard).not.toHaveTextContent("Ready to run");
  });

  it("shows the held reason instead of No blocker when blocked from starting with 0 blockers", () => {
    report = {
      computed_at: "2026-12-05T00:00:00Z",
      validation: { state: "checked" },
      areas: [{ id: "tool_binding", rows: ["r-limit"] }],
      rows: [
        {
          id: "r-limit",
          area: "tool_binding",
          status: "partial",
          measured: true,
          reason:
            "Not yet shown reaching the test world: issue_refund (no call observed yet)",
        },
      ],
      grading: { total: 4, gradable: 4, not_gradable: 0 },
    };

    const { rerender } = render(
      <Section
        selection={{
          running: 0,
          requested: 4,
          held_back: { count: 4 },
        }}
      />,
    );

    const readyCard = screen.getByTestId("ready-to-run");
    expect(readyCard).toHaveTextContent(
      "Can't start · All 4 picked scenarios are held back",
    );
    expect(readyCard).not.toHaveTextContent("No blocker");

    const limitRow = screen.getByTestId("known-limit");
    const reasonText = within(limitRow).getByText(
      /Not yet shown reaching the test world: issue_refund/,
    );
    expect(reasonText).not.toHaveStyle({ whiteSpace: "nowrap" });

    report = {
      ...report,
      validation: { state: "failed", error: { reason: "agent crashed" } },
    };
    rerender(<Section selection={{ running: 0, requested: 4 }} />);
    expect(readyCard).toHaveTextContent("Can't start · The last check failed");
    expect(readyCard).not.toHaveTextContent("No blocker");
  });

  it("says Run will validate first instead of Can't start when selection.next is validate_first", () => {
    report = {
      ...blockedReport("pair"),
      pairing: {
        evidence: "none",
        agent_version: { id: "agent-v2", label: "v2" },
      },
    };
    const { rerender } = render(
      <Section
        picks={picks}
        selection={{ running: 0, requested: 3, next: "validate_first" }}
      />,
    );
    const summary = screen.getByTestId("readiness-summary");
    expect(summary).toHaveTextContent("Run will validate first");
    expect(summary).toHaveTextContent("not checked for these versions yet");
    expect(summary).not.toHaveTextContent("Can't start");

    report = blockedReport("pair");
    rerender(
      <Section
        picks={picks}
        selection={{ running: 0, requested: 3, next: "validate_first" }}
      />,
    );
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "Run will validate first",
    );
    expect(screen.getByTestId("readiness-summary")).not.toHaveTextContent(
      "Can't start",
    );
  });

  it("says Will run unvalidated instead of Can't start when selection.next is run_unvalidated", () => {
    report = {
      ...blockedReport("pair"),
      validation: { state: "check_unavailable", error: null },
    };
    render(
      <Section
        picks={picks}
        selection={{ running: 0, requested: 3, next: "run_unvalidated" }}
      />,
    );
    const summary = screen.getByTestId("readiness-summary");
    expect(summary).toHaveTextContent("Will run unvalidated");
    expect(summary).toHaveTextContent(
      "the check couldn't run on our side, so nothing is held",
    );
    expect(summary).not.toHaveTextContent("Can't start");
  });

  it("still says Can't start when running is 0 and selection.next is absent, or when the check failed", () => {
    report = blockedReport("pair");
    const { rerender } = render(
      <Section
        picks={picks}
        selection={{ running: 0, requested: 3, next: null }}
      />,
    );
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "Can't start",
    );
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "all 3 picked scenarios are held back",
    );

    report = {
      ...blockedReport("pair"),
      validation: { state: "failed", error: null },
    };
    rerender(
      <Section
        picks={picks}
        selection={{ running: 0, requested: 3, next: "validate_first" }}
      />,
    );
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "Can't start",
    );
    expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
      "the last check failed",
    );
  });
});
