import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: the paths go through the real apiPath.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

import axios from "src/utils/axios";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { enqueueSnackbar } from "src/components/snackbar";
import VerdictAction from "../VerdictAction";
import {
  ROLLBACK_RELEASE,
  rollbackMarker,
  rollbackRecorded,
  rollbackReleaseAction,
} from "../releaseRollback";
import {
  REPLAY_SAMPLE,
  replayAction,
  replayRefusalText,
  requestReplay,
} from "../whyReplay";
import { ACTION, countWords } from "../whyApi";
import { PROMPT_EVENT, explanation } from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const RELEASE_META = {
  current: "Agent 1.9",
  previous: "Agent 1.8",
  component: "code",
  summary: "New dependency resolver.",
};
const REFUSAL = "Replays need Simulate to play back recorded tool replies.";

// The fixture's cause, as an agent release whose marker names the release
// before it (the coding agent's "Agent 1.9", which replaced 1.8).
function releaseExplanation(meta = RELEASE_META) {
  const base = explanation();
  return explanation({
    result: {
      events: base.result.events.map((event) =>
        event.id === PROMPT_EVENT
          ? {
              ...event,
              kind: "agent",
              label: "Agent 1.9",
              origin: "from release markers",
              metadata: meta,
            }
          : event,
      ),
    },
  });
}

const causeAt = (saved) =>
  saved.result.events.find((event) => event.id === PROMPT_EVENT).at;

function renderAction(
  action,
  saved = releaseExplanation(),
  { role = "Member" } = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const onClicked = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <VerdictAction
              action={action}
              explanation={saved}
              projectId="p1"
              onClicked={onClicked}
            />
          </MemoryRouter>
        </QueryClientProvider>
      </AuthContext.Provider>
    </ThemeProvider>,
  );
  return { onClicked };
}

const markers = (list) => ({ data: { result: { markers: list } } });

beforeEach(() => {
  vi.mocked(axios.get).mockReset().mockResolvedValue(markers([]));
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("rollbackReleaseAction", () => {
  it("restores the release before an agent release that made it worse", () => {
    const action = rollbackReleaseAction(releaseExplanation().result, {
      worse: true,
    });
    expect(action).toEqual({
      id: ROLLBACK_RELEASE,
      label: "Restore Agent 1.8",
      // As the design and the prompt Restore: the button's words first.
      tip: "Restore Agent 1.8 · back near 91% · Made where the agent is deployed",
      release: {
        current: "Agent 1.9",
        previous: "Agent 1.8",
        component: "code",
        at: causeAt(releaseExplanation()),
      },
    });
    // The design's buttons hold at most three words.
    expect(countWords(action.label)).toBeLessThanOrEqual(3);
  });

  it("offers nothing for a change for the better, an unknown side, or no previous release", () => {
    const result = releaseExplanation().result;
    expect(rollbackReleaseAction(result, { worse: false })).toBeNull();
    expect(rollbackReleaseAction(result, { worse: null })).toBeNull();
    for (const meta of [
      { current: "Agent 1.9" },
      { current: "Agent 1.9", previous: "  " },
      { current: "Agent 1.9", previous: "agent  1.9" },
    ]) {
      expect(
        rollbackReleaseAction(releaseExplanation(meta).result, { worse: true }),
      ).toBeNull();
    }
  });

  it("does not undo a better release that the later period ran less of", () => {
    const { result } = releaseExplanation();
    const read = result.comparisons[PROMPT_EVENT];
    const ran = (before, after, lasted) => ({
      ...result,
      comparisons: {
        [PROMPT_EVENT]: { ...read, shares: { before, after, lasted } },
      },
    });
    expect(rollbackReleaseAction(ran(0.8, 0.2), { worse: true })).toBeNull();
    expect(rollbackReleaseAction(ran(0.2, 0.8), { worse: true })).toMatchObject(
      { id: ROLLBACK_RELEASE },
    );
    // The releases after it kept what it broke: it did not go away with it.
    const kept = ran(0.3, 0, { before: 0.4, after: 1 });
    expect(rollbackReleaseAction(kept, { worse: true })).toMatchObject({
      id: ROLLBACK_RELEASE,
    });
    const lost = ran(0.8, 0, { before: 0.9, after: 0.1 });
    expect(rollbackReleaseAction(lost, { worse: true })).toBeNull();
  });

  it("offers nothing for a prompt cause or a verdict that is not a cause", () => {
    expect(
      rollbackReleaseAction(explanation().result, { worse: true }),
    ).toBeNull();
    const overlap = {
      ...releaseExplanation().result,
      verdict: { kind: "overlap" },
    };
    expect(rollbackReleaseAction(overlap, { worse: true })).toBeNull();
    expect(rollbackReleaseAction(null, { worse: true })).toBeNull();
  });

  it("records the rollback as a release named for the release rolled back to", () => {
    const { release } = rollbackReleaseAction(releaseExplanation().result, {
      worse: true,
    });
    expect(rollbackMarker("p1", release, "2026-12-20T10:00:00.000Z")).toEqual({
      projectId: "p1",
      name: "Agent 1.8",
      at: "2026-12-20T10:00:00.000Z",
      kind: "release",
      metadata: {
        kind_note: "rollback",
        previous: "Agent 1.9",
        current: "Agent 1.8",
        component: "code",
      },
    });
  });

  it("reads a rollback as recorded only from a later marker noted as one", () => {
    const release = {
      current: "Agent 1.9",
      previous: "Agent 1.8",
      at: "2026-12-12T23:59:00+00:00",
    };
    const later = {
      name: "Agent 1.8",
      at: "2026-12-20T10:00:00+00:00",
      metadata: { kind_note: "rollback" },
    };
    expect(rollbackRecorded([later], release)).toBe(later);
    const before = { ...later, at: "2026-12-01T00:00:00+00:00" };
    const unnoted = { ...later, metadata: {} };
    const other = { ...later, name: "Agent 1.7" };
    for (const marker of [before, unnoted, other]) {
      expect(rollbackRecorded([marker], release)).toBeNull();
    }
    expect(rollbackRecorded(undefined, release)).toBeNull();
  });
});

describe("Restore for an agent release", () => {
  const action = () =>
    rollbackReleaseAction(releaseExplanation().result, { worse: true });

  it("opens a drawer that says where the rollback is made and what it should do", async () => {
    const { onClicked } = renderAction(action());
    const button = screen.getByTestId("why-verdict-action");
    expect(button).toHaveTextContent("Restore Agent 1.8");
    expect(button).toHaveAttribute("data-action", ROLLBACK_RELEASE);
    fireEvent.click(button);
    expect(onClicked).toHaveBeenCalledWith(ROLLBACK_RELEASE);
    const panel = screen.getByRole("dialog", { name: "Restore Agent 1.8" });
    expect(
      within(panel).getByText("Made where the agent is deployed"),
    ).toBeInTheDocument();
    expect(within(panel).getByText("New sessions only")).toBeInTheDocument();
    expect(within(panel).getByText("After rolling back")).toBeInTheDocument();
    expect(within(panel).getByTestId("why-rollback-row")).toHaveTextContent(
      "61% → ~91%",
    );
    // Nothing pretends the rollback is made here.
    expect(within(panel).getByTestId("why-rollback-where")).toHaveTextContent(
      "Roll back to Agent 1.8 where the agent is deployed",
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("records the rollback as a release marker once it is out", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m1", name: "Agent 1.8" } },
    });
    renderAction(action());
    fireEvent.click(screen.getByTestId("why-verdict-action"));
    const panel = screen.getByRole("dialog", { name: "Restore Agent 1.8" });
    fireEvent.click(
      within(panel).getByRole("button", { name: "Record rollback" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Recorded the rollback to Agent 1.8",
        { variant: "success" },
      ),
    );
    const [path, body] = vi.mocked(axios.post).mock.calls[0];
    expect(path).toContain("/tracer/why/markers/");
    expect(body).toEqual({
      project_id: "p1",
      name: "Agent 1.8",
      at: expect.any(String),
      kind: "release",
      metadata: {
        kind_note: "rollback",
        previous: "Agent 1.9",
        current: "Agent 1.8",
        component: "code",
      },
    });
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Restore Agent 1.8" }),
      ).toBeNull(),
    );
  });

  it("says why when the rollback cannot be recorded, and keeps the drawer open", async () => {
    const reason = "You don't have permission to do that.";
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 403,
      status: false,
      result: reason,
      message: reason,
    });
    renderAction(action());
    fireEvent.click(screen.getByTestId("why-verdict-action"));
    const panel = screen.getByRole("dialog", { name: "Restore Agent 1.8" });
    fireEvent.click(
      within(panel).getByRole("button", { name: "Record rollback" }),
    );
    expect(
      await within(panel).findByTestId("why-rollback-error"),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("lets a Viewer read the drawer but not record, and says why", async () => {
    renderAction(action(), releaseExplanation(), { role: "Viewer" });
    fireEvent.click(screen.getByTestId("why-verdict-action"));
    const panel = screen.getByRole("dialog", { name: "Restore Agent 1.8" });
    // What rolling back should do still shows.
    expect(within(panel).getByTestId("why-rollback-row")).toHaveTextContent(
      "61% → ~91%",
    );
    expect(
      within(panel).getByTestId("why-rollback-where"),
    ).not.toHaveTextContent("record it here");
    const record = within(panel).getByRole("button", {
      name: "Record rollback",
    });
    expect(record).toBeDisabled();
    const reason = "Viewers can read this but can't record the rollback.";
    expect(
      within(panel).getByTestId("why-rollback-viewer-reason"),
    ).toHaveTextContent(reason);
    // The disabled button's holder takes focus, so its reason shows from
    // the keyboard too.
    expect(record.parentElement).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(record.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
    fireEvent.click(record);
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("reads Rollback recorded once a rollback marker is recorded", async () => {
    vi.mocked(axios.get).mockResolvedValue(
      markers([
        {
          id: "m1",
          name: "Agent 1.8",
          at: "2026-12-20T10:00:00+00:00",
          metadata: { kind_note: "rollback" },
        },
      ]),
    );
    renderAction(action());
    await waitFor(() =>
      expect(screen.getByTestId("why-verdict-action")).toHaveTextContent(
        "Rollback recorded",
      ),
    );
    expect(screen.getByTestId("why-verdict-action")).toBeDisabled();
  });
});

describe("The replay", () => {
  const BUILT = { built: true };

  it("is offered for no verdict while Simulate can't run one", () => {
    expect(replayAction({ verdict: { kind: "overlap" } })).toBeNull();
  });

  it("is, once built, the action for changes that landed together only", () => {
    expect(replayAction({ verdict: { kind: "overlap" } }, BUILT)).toEqual({
      id: ACTION.REPLAY,
      label: "Test each change",
      tip: "Replays the same conversations in Simulate with each change alone",
    });
    for (const kind of ["cause", "timing", "unknown", "noise", "partial"]) {
      expect(replayAction({ verdict: { kind } }, BUILT)).toBeNull();
    }
    expect(replayAction(null, BUILT)).toBeNull();
  });

  it("reads the server's refusal with what the replay would take", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 409,
      status: false,
      code: "replay_unavailable",
      result: { message: REFUSAL, estimate: { minutes: 3, credits: 40 } },
    });
    const answer = await requestReplay("e1");
    const [path, body] = vi.mocked(axios.post).mock.calls[0];
    expect(path).toContain("/tracer/why/replay/");
    expect(body).toEqual({ explanation_id: "e1", sample: REPLAY_SAMPLE });
    expect(answer).toEqual({
      refused: { message: REFUSAL, estimate: { minutes: 3, credits: 40 } },
    });
    expect(replayRefusalText(answer.refused)).toBe(
      `${REFUSAL} · 200 conversations · about 3 min · 40 credits`,
    );
  });

  it("passes on any other failure, and a started replay", async () => {
    const failure = { statusCode: 403, status: false, message: "No access" };
    vi.mocked(axios.post).mockRejectedValueOnce(failure);
    await expect(requestReplay("e1")).rejects.toBe(failure);
    vi.mocked(axios.post).mockResolvedValueOnce({
      data: { result: { id: "r1" } },
    });
    await expect(requestReplay("e1")).resolves.toEqual({
      started: { id: "r1" },
    });
  });

  it("says only the reason when the server names no estimate", () => {
    expect(replayRefusalText({ message: REFUSAL, estimate: null })).toBe(
      REFUSAL,
    );
    expect(replayRefusalText(null)).toBe("Replay isn't available yet.");
  });

  it("disables the button with the reason once the server refuses", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 409,
      status: false,
      code: "replay_unavailable",
      result: { message: REFUSAL, estimate: { minutes: 3, credits: 40 } },
    });
    const { onClicked } = renderAction(
      replayAction({ verdict: { kind: "overlap" } }, BUILT),
      explanation(),
    );
    const button = screen.getByTestId("why-verdict-action");
    expect(button).toHaveTextContent("Test each change");
    fireEvent.click(button);
    expect(onClicked).toHaveBeenCalledWith(ACTION.REPLAY);
    const refused = await screen.findByTestId("why-replay-refused");
    expect(screen.getByTestId("why-verdict-action")).toBeDisabled();
    fireEvent.mouseOver(refused);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(REFUSAL);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      `${REFUSAL} · 200 conversations · about 3 min · 40 credits`,
      { variant: "info" },
    );
  });
});
