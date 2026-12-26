import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  attemptDetail,
  attemptLog,
  attemptsFixture,
} from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runParts";
import {
  attemptFromApi,
  attemptLogFromApi,
} from "src/api/rl-training/runDetail";

const reads = vi.hoisted(() => ({ attempt: null, log: null }));
vi.mock("src/api/rl-training/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useAttempt: () => reads.attempt,
  useAttemptLog: () => reads.log,
}));

const { default: RlAttemptDrawer } = await import("../RlAttemptDrawer");

const theme = createTheme({ palette: palette("light") });
// Like the attempts list: 1 fails (hosted agent), 2 isn't scored (outside agent), 4 predates
// #9036, 6 kept no log.
const refOf = (index) => attemptsFixture.full[index - 1].attempt_ref;
const ok = (index, mode = "full") => ({
  data: attemptFromApi(attemptDetail(refOf(index), mode)),
  isError: false,
  refetch: vi.fn(),
});
const logOk = (index, mode = "full") => {
  const body = attemptLog(refOf(index), mode);
  return { data: body && attemptLogFromApi(body), isError: false };
};
const drawer = (index, result) => (
  <ThemeProvider theme={theme}>
    <RlAttemptDrawer
      envId="env-1"
      attempt={{
        id: refOf(index),
        scenarioName: "Rebook a delayed flight 1",
        number: index,
        round: 1,
        checkpoint: "ckpt-100",
        result,
      }}
      open
      onClose={() => {}}
    />
  </ThemeProvider>
);
const renderDrawer = (index = 1, result = "failed") =>
  render(drawer(index, result));

beforeEach(() => {
  reads.log = { data: undefined, isError: false };
});

describe("RlAttemptDrawer", () => {
  it("shows a hosted agent's transcript with its tool call, and each rule met, not met or not checked", () => {
    reads.attempt = ok(1);
    renderDrawer(1);
    expect(
      screen.getByText("Round 1 · ckpt-100 · Attempt 1"),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    const rules = within(screen.getByLabelText("Pass rules"));
    expect(rules.getByText("Met")).toBeInTheDocument();
    expect(rules.getByText("Not met")).toBeInTheDocument();
    expect(rules.getByText("Not checked")).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText("Search transcript"),
    ).toBeInTheDocument();
  });

  it("shows an outside agent's replay sent before #9036 as one ordered list", () => {
    reads.attempt = ok(4);
    renderDrawer(4);
    expect(
      screen.getByRole("columnheader", { name: "Step" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Yes, please rebook me.")).toBeInTheDocument();
    expect(
      screen.getByText('→ {"error": "booking not found"}'),
    ).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search transcript")).toBeNull();
  });

  it("says why an attempt wasn't scored, with no rules", () => {
    reads.attempt = ok(2);
    renderDrawer(2, "not_scored");
    expect(screen.getByText("Not scored")).toBeInTheDocument();
    expect(screen.getByText("Could not be graded")).toBeInTheDocument();
    expect(screen.queryByLabelText("Pass rules")).toBeNull();
  });

  it("says Cancelled once for a cancelled attempt", () => {
    reads.attempt = ok(8);
    renderDrawer(8, "cancelled");
    expect(screen.getAllByText("Cancelled")).toHaveLength(1);
  });

  it("says so when an unscored attempt sent no reason", () => {
    reads.attempt = ok(2, "long");
    renderDrawer(2, "not_scored");
    expect(screen.getByText("No reason was sent.")).toBeInTheDocument();
  });

  it("opens another attempt on Replay", async () => {
    reads.attempt = ok(1);
    reads.log = logOk(1);
    const { rerender } = renderDrawer(1);
    await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
    rerender(drawer(3, "passed"));
    expect(screen.getByRole("tab", { name: "Replay" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("shows Logs only once the attempt says it kept one, and reads a log not kept as none", async () => {
    // Loading: no Logs tab yet, so one kept from it never comes and goes.
    reads.attempt = { data: undefined, isError: false, refetch: vi.fn() };
    const { rerender, unmount } = renderDrawer(6, "passed");
    expect(screen.queryByRole("tab", { name: "Logs" })).toBeNull();
    reads.attempt = ok(6);
    rerender(drawer(6, "passed"));
    expect(screen.queryByRole("tab", { name: "Logs" })).toBeNull();
    unmount();
    // No has_log: the log is read, and its 404 log_not_kept arrives as null.
    reads.attempt = ok(4);
    reads.log = logOk(4);
    renderDrawer(4, "failed");
    await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
    expect(screen.getByText("No log for this attempt.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Replay" })).toBeNull();
  });

  it.each([
    [
      "outside_agent",
      "This log lists tool calls. See the conversation in Replay.",
    ],
    ["hosted_agent", "See the conversation in Replay."],
    [undefined, "See the conversation in Replay."],
  ])("points from a %s attempt's log to its replay", async (kind, line) => {
    const attempt = ok(1);
    reads.attempt = { ...attempt, data: { ...attempt.data, kind } };
    reads.log = logOk(1);
    renderDrawer(1);
    await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
    const link = screen.getByRole("button", { name: "Replay" });
    expect(link.parentElement.textContent).toBe(line);
    link.focus();
    await userEvent.keyboard("{Enter}");
    const replay = screen.getByRole("tab", { name: "Replay" });
    expect(replay).toHaveAttribute("aria-selected", "true");
    expect(replay).toHaveFocus();
  });

  it("loads as a skeleton, fails with one Try again, and says when nothing was sent", async () => {
    reads.attempt = { data: undefined, isError: false, refetch: vi.fn() };
    const { rerender, unmount } = renderDrawer();
    const skeleton = screen.getByTestId("rl-attempt-skeleton");
    expect(skeleton.querySelectorAll(".MuiSkeleton-circular")).toHaveLength(3);
    // An unscored row has a reason line where the rules would be.
    rerender(drawer(2, "not_scored"));
    expect(
      screen
        .getByTestId("rl-attempt-skeleton")
        .querySelectorAll(".MuiSkeleton-circular"),
    ).toHaveLength(0);
    unmount();

    const refetch = vi.fn();
    reads.attempt = { data: undefined, isError: true, refetch };
    renderDrawer();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("says when an attempt has no replay yet, and its log doesn't point there", async () => {
    reads.attempt = ok(1, "empty");
    reads.log = logOk(1);
    renderDrawer();
    expect(
      screen.getByText("No replay for this attempt yet."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
    expect(screen.getByText("Attempt log")).toBeInTheDocument();
    expect(screen.queryByText(/See the conversation/)).toBeNull();
  });
});
