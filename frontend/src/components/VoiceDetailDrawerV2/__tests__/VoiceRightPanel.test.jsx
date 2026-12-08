import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import VoiceRightPanel from "../VoiceRightPanel";

vi.mock("src/sections/falcon-ai/helpers/openFixWithFalcon", () => ({
  openFixWithFalcon: vi.fn(),
}));

vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: () => <div>Annotations</div>,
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

  describe("content_unavailable on the call's root span", () => {
    const observeCall = (rootMarker) => ({
      id: "call-cu",
      module: "simulate",
      status: "completed",
      provider: "vapi",
      transcript: [],
      observation_span: [
        {
          id: "root-span",
          parent_span_id: null,
          observation_type: "conversation",
          span_attributes: { "call.duration": 42 },
          ...(rootMarker && { content_unavailable: rootMarker }),
        },
      ],
    });

    it("unit: marks a call whose root input is only the stored preview", () => {
      renderWithQueryClient(<VoiceRightPanel data={observeCall(["input"])} />);
      expect(screen.getByTestId("content-unavailable-chip")).toBeVisible();
      expect(
        screen.getByText("Full content unavailable — preview shown"),
      ).toBeInTheDocument();
    });

    it("unit: shows no marker for a call with its full content", () => {
      renderWithQueryClient(<VoiceRightPanel data={observeCall(undefined)} />);
      expect(
        screen.queryByTestId("content-unavailable-chip"),
      ).not.toBeInTheDocument();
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
