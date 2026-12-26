/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {}, runResultsV3: {} },
}));

const mocks = vi.hoisted(() => ({ ask: vi.fn() }));
vi.mock("src/api/simulate-environments/runInsights", () => ({
  runInsightsKeys: { cost: (id) => ["run-insights", id, "cost"] },
  askRunReport: (...args) => mocks.ask(...args),
}));
vi.mock("src/sections/projects/Insights/reportContext", () => ({
  useReport: () => ({ refIndex: new Map() }),
}));
// Observe's answer view: here only what a turn says and how it ended.
vi.mock("src/sections/projects/Insights/AskPanel", () => ({
  Answer: ({ turn, onRetry }) => (
    <li>
      <span>{`q: ${turn.question}`}</span>
      <span>{`status: ${turn.status}`}</span>
      {turn.error ? <span>{turn.error}</span> : null}
      {turn.status === "error" ? (
        <button type="button" onClick={onRetry}>
          retry
        </button>
      ) : null}
    </li>
  ),
}));

const { default: RunAskPanel } = await import("../RunAskPanel");

const RUN = { id: "run-ask-1", analysed_count: 4 };
const ANSWER = { answer: [{ text: "Refunds fail on identity checks." }] };

const renderPanel = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RunAskPanel
        run={RUN}
        executionId="ex1"
        templateTitle="Where is the agent failing?"
        {...props}
      />
    </QueryClientProvider>,
  );

beforeEach(() => {
  globalThis.sessionStorage.clear();
  mocks.ask.mockReset();
});

describe("RunAskPanel", () => {
  it("asks the run's own route and shows the question with its status", async () => {
    const user = userEvent.setup();
    mocks.ask.mockResolvedValue(ANSWER);
    renderPanel();

    await user.type(
      screen.getByRole("textbox", {
        name: "Your question about this run report",
      }),
      "Why do refunds fail?",
    );
    await user.click(screen.getByRole("button", { name: "Ask" }));

    expect(mocks.ask).toHaveBeenCalledWith("ex1", "run-ask-1", {
      question: "Why do refunds fail?",
      history: [],
    });
    expect(await screen.findByText("q: Why do refunds fail?")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByText("status: done")).toBeInTheDocument(),
    );
  });

  it("asks a suggested question in one click", async () => {
    const user = userEvent.setup();
    mocks.ask.mockResolvedValue(ANSWER);
    renderPanel();

    await user.click(
      screen.getByRole("button", { name: "Which personas are hit hardest?" }),
    );

    expect(mocks.ask).toHaveBeenCalledWith(
      "ex1",
      "run-ask-1",
      expect.objectContaining({ question: "Which personas are hit hardest?" }),
    );
  });

  it("says why a question failed and asks it again on retry", async () => {
    const user = userEvent.setup();
    mocks.ask
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce(ANSWER);
    renderPanel();

    await user.click(
      screen.getByRole("button", { name: "Which personas are hit hardest?" }),
    );
    expect(await screen.findByText("status: error")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "retry" }));

    await waitFor(() =>
      expect(screen.getByText("status: done")).toBeInTheDocument(),
    );
    expect(mocks.ask).toHaveBeenCalledTimes(2);
  });

  it("asks nothing while the report can't be asked about", async () => {
    // The chips are inert on screen; the click is forced to prove the handler holds too.
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderPanel({ disabledReason: "Wait for this run to finish." });

    expect(screen.getByText("Wait for this run to finish.")).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Which personas are hit hardest?" }),
    );

    expect(
      screen.getByRole("textbox", {
        name: "Your question about this run report",
      }),
    ).toBeDisabled();
    expect(mocks.ask).not.toHaveBeenCalled();
  });

  it("keeps each run's thread apart", async () => {
    const user = userEvent.setup();
    mocks.ask.mockResolvedValue(ANSWER);
    const first = renderPanel();
    await user.click(
      screen.getByRole("button", { name: "Which personas are hit hardest?" }),
    );
    await screen.findByText("status: done");
    first.unmount();

    renderPanel({ run: { id: "run-ask-2", analysed_count: 4 } });

    expect(screen.queryByText(/^q: /)).toBeNull();
  });
});
