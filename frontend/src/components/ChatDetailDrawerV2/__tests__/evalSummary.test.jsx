import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import EvalsTabView from "src/components/traceDetail/EvalsTabView";
import ChatRightPanel from "../ChatRightPanel";
import VoiceRightPanel from "src/components/VoiceDetailDrawerV2/VoiceRightPanel";

const sent = vi.hoisted(() => vi.fn());
vi.mock("src/sections/falcon-ai/helpers/openFixWithFalcon", () => ({
  openFixWithFalcon: sent,
}));

const wrap = (el) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {el}
    </QueryClientProvider>,
  );

const data = {
  id: "c1",
  module: "simulate",
  status: "completed",
  messages: [],
  transcript: [],
  scenario_columns: {},
  eval_metrics: {
    a: { id: "a", name: "own_threshold", value: 0.4, type: "score" },
    b: { id: "b", name: "tone_check", value: "Failed", type: "Pass/Fail" },
  },
  evaluations: [
    { id: "a", name: "own_threshold", passed: true },
    { id: "b", name: "tone_check", passed: false },
  ],
};

it("one pass beside two evals that could not run", () => {
  render(
    <EvalsTabView
      evals={[
        {
          id: "1",
          eval_name: "Correct",
          passed: true,
          score: 100,
          status: "completed",
        },
        { id: "2", eval_name: "Safety", status: "errored", error: true },
        { id: "3", eval_name: "Tone", status: "timed_out", score: null },
        { id: "4", eval_name: "Format", status: "skipped" },
      ]}
      onFixWithFalcon={vi.fn()}
    />,
  );
  expect(screen.getByText("1/1 passed")).toBeInTheDocument();
  expect(screen.getByText("2 could not run")).toBeInTheDocument();
  expect(screen.getByText("1 skipped")).toBeInTheDocument();
  expect(screen.queryByText("Fix with AI")).toBeNull();
});
it("finished label evals", () => {
  render(
    <EvalsTabView
      evals={[
        {
          id: "1",
          eval_name: "Tone",
          score: null,
          score_label: "joy",
          status: "completed",
        },
        {
          id: "2",
          eval_name: "Topic",
          score: null,
          score_label: "billing",
          status: "completed",
        },
      ]}
      onFixWithFalcon={vi.fn()}
    />,
  );
  expect(screen.getByText("No pass or fail verdicts")).toBeInTheDocument();
});
it.each([
  ["chat", ChatRightPanel],
  ["voice", VoiceRightPanel],
])("%s drawer", async (name, Panel) => {
  sent.mockClear();
  wrap(<Panel data={data} />);
  await userEvent.click(screen.getByRole("tab", { name: /Evals/ }));
  expect(screen.getByText("1/2 passed")).toBeInTheDocument();
  fireEvent.click(screen.getAllByText("Fix with AI")[0]);
  expect(sent.mock.calls[0][0].context.evals_summary).toBe("1/2 passed");
  expect(sent.mock.calls[0][0].context.failing_evals).toHaveLength(1);
});
