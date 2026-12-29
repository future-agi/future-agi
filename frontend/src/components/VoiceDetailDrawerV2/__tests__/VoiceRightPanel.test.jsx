import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import VoiceRightPanel from "../VoiceRightPanel";

const perms = vi.hoisted(() => ({ canEdit: true }));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: perms.canEdit, canDelete: false }),
}));

vi.mock("src/sections/falcon-ai/helpers/openFixWithFalcon", () => ({
  openFixWithFalcon: vi.fn(),
}));

vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: ({ renderActions }) => (
    <div>
      Annotations
      {renderActions}
    </div>
  ),
}));

const renderWithQueryClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("VoiceRightPanel", () => {
  beforeEach(() => {
    perms.canEdit = true;
  });

  it("shows the analytics when the next call has no such tab, and comes back to it", async () => {
    const call = (id, extra) => ({
      id,
      module: "simulate",
      status: "completed",
      provider: "vapi",
      transcript: [],
      ...extra,
    });
    const withScenario = call("call-1", {
      scenario_columns: {
        situation: {
          value: "Late pickup",
          visible: true,
          column_name: "situation",
          data_type: "text",
        },
      },
    });
    const client = new QueryClient();
    const panel = (data) => (
      <QueryClientProvider client={client}>
        <VoiceRightPanel data={data} />
      </QueryClientProvider>
    );
    const { rerender } = render(panel(withScenario));
    await userEvent.click(screen.getByRole("tab", { name: "Scenario" }));
    expect(screen.getByText("Late pickup")).toBeInTheDocument();

    rerender(panel(call("call-2")));
    expect(screen.getByRole("tab", { name: "Call Analytics" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      screen.getByText("No call analytics data available"),
    ).toBeInTheDocument();

    rerender(panel(withScenario));
    expect(screen.getByText("Late pickup")).toBeInTheDocument();
  });

  it("falls back to simulation attributes when the linked span has empty attributes", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "vapi",
          attributes: {
            raw_log: { room_sid: "RM_test" },
            "vapi.call_id": "call-1",
          },
          observation_span: [
            {
              id: "span-1",
              parent_span_id: null,
              observation_type: "conversation",
              span_attributes: {},
            },
          ],
          transcript: [],
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Attributes" }));

    expect(screen.getByText("raw_log")).toBeInTheDocument();
    expect(screen.getByText("vapi.call_id")).toBeInTheDocument();
  });

  it("shows utterance-level error localization when an environment eval is expanded", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "livekit",
          transcript: [],
          eval_metrics: {
            "eval-1": {
              id: "eval-1",
              name: "Greeting quality",
              value: "Failed",
              type: "Pass/Fail",
              reason: "The greeting was not appropriate.",
              error_localizer: true,
              error_localizer_status: "completed",
              selected_input_key: "conversation",
              input_data: {
                conversation:
                  "Simulator: Hello.\nAgent: Stop wasting my time.\nSimulator: Goodbye.",
              },
              input_types: { conversation: "text" },
              error_analysis: {
                conversation: [
                  {
                    orgSen: { startIdx: 25, endIdx: 46 },
                    reason: "The agent utterance is hostile.",
                  },
                ],
              },
            },
          },
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));
    await userEvent.click(screen.getByText("Greeting quality"));

    expect(screen.getByText("Possible Error")).toBeInTheDocument();
    expect(screen.getByText("Stop wasting my time.")).toBeInTheDocument();
  });

  it("counts a scored choice eval as passed and still shows its choice", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "livekit",
          transcript: [],
          eval_metrics: {
            "eval-1": {
              name: "customer_agent_query_handling",
              output: { score: 1.0, choice: "always" },
              output_type: "choices",
              status: "Completed",
            },
            "eval-2": {
              name: "call_opening_handling",
              output: "Failed",
              output_type: "Pass/Fail",
              status: "Completed",
            },
          },
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));

    expect(screen.getByText("always")).toBeInTheDocument();
    expect(screen.getByText(/1\/2 passed/)).toBeInTheDocument();
  });

  it("counts a choice eval by the server's verdict when the detail sends only its answer", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "vapi",
          transcript: [],
          eval_metrics: {
            "eval-loop": {
              id: "eval-loop",
              name: "customer_agent_loop_detection",
              value: ["never"],
              type: "choices",
              status: "Completed",
            },
            "eval-repeat": {
              id: "eval-repeat",
              name: "customer_agent_repetition",
              value: ["often"],
              type: "choices",
              status: "Completed",
            },
            "eval-tone": {
              id: "eval-tone",
              name: "conversational_naturalness",
              value: "Passed",
              type: "Pass/Fail",
              status: "Completed",
            },
          },
          evaluations: [
            { id: "eval-loop", passed: true },
            { id: "eval-repeat", passed: false },
            { id: "eval-tone", passed: true },
          ],
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));

    expect(screen.getByText("never")).toBeInTheDocument();
    expect(screen.getByText(/2\/3 passed/)).toBeInTheDocument();
    expect(screen.getByText(/1 failed/)).toBeInTheDocument();
  });

  it("marks required and optional evals and shows the score each one needs", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "livekit",
          transcript: [],
          eval_metrics: {
            "eval-task": {
              id: "eval-task",
              name: "task_completion",
              value: 0.65,
              type: "score",
            },
            "eval-tone": {
              id: "eval-tone",
              name: "tone",
              value: "Passed",
              type: "Pass/Fail",
            },
          },
          evaluations: [
            {
              id: "eval-task",
              passed: false,
              required: true,
              optional: false,
              pass_threshold: 0.7,
            },
            {
              id: "eval-tone",
              passed: true,
              required: false,
              optional: true,
              pass_threshold: null,
            },
          ],
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));

    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(1);
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(1);
    expect(screen.getAllByText(/^pass ≥/)).toHaveLength(1);
    expect(screen.getByText("pass ≥ 70%")).toBeInTheDocument();
  });

  it("marks a removed eval and leaves it out of the pass count", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-1",
          module: "simulate",
          status: "completed",
          provider: "vapi",
          transcript: [],
          eval_metrics: {
            "eval-tone": {
              id: "eval-tone",
              name: "conversational_naturalness",
              value: "Passed",
              type: "Pass/Fail",
              status: "Completed",
            },
            "eval-old": {
              id: "eval-old",
              name: "old_check",
              value: "Failed",
              type: "Pass/Fail",
              status: "Completed",
              removed: true,
            },
          },
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));

    expect(screen.getByTestId("removed-eval-marker")).toBeInTheDocument();
    expect(screen.getByText(/1\/1 passed/)).toBeInTheDocument();
    expect(screen.queryByText(/1 failed/)).toBeNull();
  });

  it("shows image-region error localization when an image eval is expanded", async () => {
    const getContext = vi
      .spyOn(HTMLCanvasElement.prototype, "getContext")
      .mockReturnValue({ clearRect: vi.fn() });

    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-image",
          module: "simulate",
          status: "completed",
          provider: "browser",
          transcript: [],
          eval_metrics: {
            "eval-image": {
              id: "eval-image",
              name: "Screenshot quality",
              value: "Failed",
              type: "Pass/Fail",
              error_localizer: true,
              error_localizer_status: "completed",
              selected_input_key: "screenshot",
              input_data: {
                screenshot:
                  "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==",
              },
              input_types: { screenshot: "image" },
              error_analysis: {
                screenshot: [
                  {
                    orgPatch: {
                      coordinates: {
                        topLeft: [0, 0],
                        bottomRight: [1, 1],
                      },
                    },
                    reason: "The button is obscured.",
                  },
                ],
              },
            },
          },
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));
    await userEvent.click(screen.getByText("Screenshot quality"));

    expect(screen.getByText("Possible Error")).toBeInTheDocument();
    expect(screen.getByAltText("Overlayed")).toHaveAttribute(
      "src",
      expect.stringContaining("data:image/gif;base64"),
    );
    getContext.mockRestore();
  });

  describe("Fix with AI on the Evals tab", () => {
    const failingEval = {
      id: "call-2",
      module: "simulate",
      status: "completed",
      provider: "livekit",
      transcript: [],
      eval_metrics: {
        "eval-1": {
          id: "eval-1",
          name: "Concise replies",
          value: "Failed",
          type: "Pass/Fail",
          reason: "Four sentences where three were allowed.",
        },
      },
    };

    it("shows by default, on the summary bar and on the expanded failing eval", async () => {
      renderWithQueryClient(<VoiceRightPanel data={failingEval} />);
      await userEvent.click(screen.getByRole("tab", { name: "Evals" }));
      expect(screen.getAllByText("Fix with AI")).toHaveLength(1);
      await userEvent.click(screen.getByText("Concise replies"));
      expect(screen.getAllByText("Fix with AI")).toHaveLength(2);
    });

    it("keeps the eval list and Falcon when the call also carries a rollup", async () => {
      const withRollup = {
        ...failingEval,
        eval_rollup: {
          scope: "trace",
          evals: [
            {
              eval_config_id: "eval-1",
              eval_name: "Concise replies",
              aggregate: { pass: 0, fail: 1 },
              spans: [{ span_id: "root", span_name: "call", value: "Failed" }],
            },
          ],
        },
      };
      renderWithQueryClient(<VoiceRightPanel data={withRollup} />);
      await userEvent.click(screen.getByRole("tab", { name: "Evals" }));
      expect(
        screen.getByPlaceholderText("Search evals..."),
      ).toBeInTheDocument();
      expect(screen.getAllByText("Fix with AI")).toHaveLength(1);
      await userEvent.click(screen.getByText("Concise replies"));
      expect(screen.getAllByText("Fix with AI")).toHaveLength(2);
      expect(
        screen.getByRole("button", { name: /per-span breakdown/i }),
      ).toBeInTheDocument();
    });

    it("hides when the host has no Falcon flow wired", async () => {
      renderWithQueryClient(
        <VoiceRightPanel data={failingEval} showFixWithFalcon={false} />,
      );
      await userEvent.click(screen.getByRole("tab", { name: "Evals" }));
      await userEvent.click(screen.getByText("Concise replies"));
      expect(screen.queryByText("Fix with AI")).not.toBeInTheDocument();
    });
  });

  it("drops the Annotations tab, and its Add Label, when the host hides it", () => {
    const call = {
      id: "call-1",
      module: "simulate",
      status: "completed",
      transcript: [],
    };
    const { unmount } = renderWithQueryClient(<VoiceRightPanel data={call} />);
    expect(
      screen.getByRole("tab", { name: "Annotations" }),
    ).toBeInTheDocument();
    unmount();

    renderWithQueryClient(<VoiceRightPanel data={call} hideAnnotationTab />);
    expect(screen.queryByRole("tab", { name: "Annotations" })).toBeNull();
    expect(screen.queryByText("Add Label")).toBeNull();
  });

  it("hides Add Label on the Annotations tab for viewers", async () => {
    const call = {
      id: "call-1",
      module: "project",
      status: "completed",
      transcript: [],
    };
    perms.canEdit = false;
    const { unmount } = renderWithQueryClient(
      <VoiceRightPanel data={call} onAction={vi.fn()} />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "Annotations" }));
    expect(screen.queryByText("Add Label")).toBeNull();
    unmount();

    perms.canEdit = true;
    renderWithQueryClient(<VoiceRightPanel data={call} onAction={vi.fn()} />);
    await userEvent.click(screen.getByRole("tab", { name: "Annotations" }));
    expect(screen.getByText("Add Label")).toBeInTheDocument();
  });

  it("drops the lifecycle Status chip when the host hides it", () => {
    const call = {
      id: "call-1",
      module: "simulate",
      call_type: "voice",
      status: "completed",
      transcript: [],
    };
    const { unmount } = renderWithQueryClient(<VoiceRightPanel data={call} />);
    expect(screen.getByText("Status : completed")).toBeInTheDocument();
    unmount();

    renderWithQueryClient(<VoiceRightPanel data={call} hideStatusChip />);
    expect(screen.queryByText(/^Status :/)).toBeNull();
    expect(screen.getByText("Type : voice")).toBeInTheDocument();
  });

  it("shows the Scenario tab for a call with a persona but no scenario columns", () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-3",
          module: "simulate",
          status: "completed",
          provider: "livekit",
          transcript: [],
          scenario_columns: {},
          persona_details: {
            name: "Siddharth Nair",
            voice: null,
            age: null,
            traits: [],
          },
        }}
      />,
    );
    expect(screen.getByRole("tab", { name: "Scenario" })).toBeInTheDocument();
  });

  describe("stop latency on Call Analytics", () => {
    const renderCall = (extra) =>
      renderWithQueryClient(
        <VoiceRightPanel
          data={{
            id: "call-5",
            module: "simulate",
            status: "completed",
            provider: "livekit",
            transcript: [],
            user_interruption_count: 1,
            ai_interruption_count: 0,
            ...extra,
          }}
        />,
      );

    it("shows the agent's stop time after the user interrupts, in ms", () => {
      renderCall({ avg_stop_time_after_interruption: 640 });
      expect(screen.getByText("Stop latency")).toBeInTheDocument();
      expect(screen.getByText("640ms")).toBeInTheDocument();
    });

    it("keeps a measured zero", () => {
      renderCall({ avg_stop_time_after_interruption: 0 });
      expect(screen.getByText("Stop latency")).toBeInTheDocument();
      expect(screen.getByText("0ms")).toBeInTheDocument();
    });

    it("shows a dash when the call has no stop time", () => {
      renderCall({ avg_stop_time_after_interruption: null });
      expect(screen.getByText("Stop latency").parentElement).toHaveTextContent(
        "Stop latency—",
      );
    });
  });

  it("still has no Scenario tab when there is neither", () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "call-4",
          module: "simulate",
          status: "completed",
          provider: "livekit",
          transcript: [],
          scenario_columns: {},
          persona_details: { name: null, voice: null, age: null, traits: [] },
        }}
      />,
    );
    expect(
      screen.queryByRole("tab", { name: "Scenario" }),
    ).not.toBeInTheDocument();
  });
});

describe("VoiceRightPanel Observe pre-scaled percentage evals", () => {
  it("preserves <= 1% Observe eval_outputs without multiplying by 100 and counts them as failed", async () => {
    renderWithQueryClient(
      <VoiceRightPanel
        data={{
          id: "observe-call-1",
          module: "observe",
          status: "completed",
          transcript: [],
          eval_outputs: {
            "cfg-half": {
              id: "cfg-half",
              name: "Half percent eval",
              output: 0.5,
              output_type: "score",
            },
            "cfg-one": {
              id: "cfg-one",
              name: "One percent eval",
              output: 1,
              output_type: "score",
            },
            "cfg-pass": {
              id: "cfg-pass",
              name: "Passing eval",
              output: 85,
              output_type: "score",
            },
          },
        }}
      />,
    );

    await userEvent.click(screen.getByRole("tab", { name: "Evals" }));

    expect(screen.getByText("0.5%")).toBeInTheDocument();
    expect(screen.getByText("1%")).toBeInTheDocument();
    expect(screen.getByText("85%")).toBeInTheDocument();
    expect(screen.queryByText("50%")).toBeNull();
    expect(screen.queryByText("100%")).toBeNull();
    expect(screen.getByText(/1\/3 passed/)).toBeInTheDocument();
  });
});
