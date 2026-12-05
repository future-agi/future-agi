import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

// The real Browser panel, under a drawer whose deployment has actors off.
const mocks = vi.hoisted(() => ({ callDetail: null, browser: null }));

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCallDetail: () => ({
      callDetail: mocks.callDetail,
      isLoading: false,
      error: null,
    }),
    useHasWorkers: () => false,
    useCallWorkers: () => ({ data: undefined, isError: false }),
    useCallTraces: () => ({ projectId: null, traces: [], isError: false }),
    useCallBrowser: () => ({
      data: mocks.browser,
      isLoading: false,
      isError: false,
    }),
  };
});

const { default: ChatCallDrawer } = await import("../ChatCallDrawer");
const { TRIAL_BROWSER_COPY } = await import("../trialBrowser.constants");
const { TRIAL_CHANGES_COPY } = await import("../trialChanges.constants");

const agentEntry = (blocked) => ({
  who: "agent",
  name: "Agent",
  attempted: 1,
  committed: 0,
  blocked,
});

describe("ChatCallDrawer browser, a door trial with actors off", () => {
  it("shows the page the agent's browser was refused in the Browser tab, where no World state tab is offered", async () => {
    mocks.callDetail = {
      actorsEnabled: false,
      browserEnvironment: true,
      trial_state: {
        recorded: true,
        state_changes: [
          agentEntry([
            {
              host: "www.example.com",
              via: "browser",
              what: "navigation",
              count: 1,
            },
          ]),
        ],
        notices: [],
      },
    };
    mocks.browser = {
      state: "listed",
      capped: false,
      level_keeps_none: false,
      screenshots: [],
      more: 0,
      blocked_source: "record",
    };
    render(
      <ChatCallDrawer
        task={{ id: "call-execution-door", status: "completed" }}
        onClose={vi.fn()}
      />,
    );
    // Actors are off and the trial has no shared records: the World state tab is not offered.
    expect(
      screen.queryByRole("tab", { name: TRIAL_CHANGES_COPY.tab }),
    ).toBeNull();
    await userEvent.click(
      screen.getByRole("tab", { name: TRIAL_BROWSER_COPY.tab }),
    );
    expect(
      screen.getAllByTestId("blocked-page").map((one) => one.textContent),
    ).toEqual(["www.example.com ×1"]);
    mocks.callDetail = null;
    mocks.browser = null;
  });
});
