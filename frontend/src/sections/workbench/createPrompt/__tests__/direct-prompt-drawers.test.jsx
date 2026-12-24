import React from "react";
import { act, render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { useMutation } from "@tanstack/react-query";
import { runPromptOverSocket } from "../common";
import GeneratePromptDrawer from "src/components/GeneratePromptDrawer/GeneratePromptDrawer";
import ImprovePromptDrawer from "src/components/ImprovePromptDrawer/ImprovePromptDrawer";
import DataTabImprove from "src/sections/develop-detail/DataTab/ImprovePrompt/ImprovePrompt";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("@tanstack/react-query", () => ({ useMutation: vi.fn() }));
vi.mock("../common", async (original) => ({
  ...(await original()),
  runPromptOverSocket: vi.fn(() => ({ close: vi.fn() })),
}));
vi.mock("../hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => "ws://localhost:8000/ws/prompt-stream/?ticket=test",
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useImprovePromptStore: () => ({ improvePrompt: {} }),
  useRunPromptStoreShallow: () => vi.fn(),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [],
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/GeneratePromptDrawer/GeneratePromptForm", () => ({
  default: () => null,
}));
vi.mock("src/components/GeneratePromptDrawer/GeneratedPromptField", () => ({
  default: () => null,
}));
vi.mock("src/components/ImprovePromptDrawer/ImprovePromptFormLeft", () => ({
  default: () => null,
}));
vi.mock("src/components/ImprovePromptDrawer/ImprovedPrompt", () => ({
  default: () => null,
}));
vi.mock("src/components/prompt-section", () => ({ PromptSection: () => null }));
vi.mock("src/components/FormSelectField", () => ({
  FormSelectField: () => null,
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));

const drawers = [
  [
    "Generate",
    GeneratePromptDrawer,
    "generate_prompt",
    "generate_initial_prompt",
  ],
  ["Improve", ImprovePromptDrawer, "improve_prompt", "generate_refined_prompt"],
  [
    "DataTab Improve",
    DataTabImprove,
    "improve_prompt",
    "generate_refined_prompt",
  ],
];

describe.each(drawers)(
  "%s direct drawer",
  (_name, Drawer, type, current_activity) => {
    beforeEach(() => {
      vi.clearAllMocks();
      useMutation.mockReturnValue({ mutate: vi.fn() });
    });

    function start() {
      render(
        <Drawer
          open
          promptFor={0}
          onClose={vi.fn()}
          onApplyPrompt={vi.fn()}
          existingPrompt="before"
          allColumns={[]}
        />,
      );
      const [{ mutationFn }] = useMutation.mock.calls[0];
      const outcome = mutationFn({}).then(
        () => "resolved",
        () => "rejected",
      );
      const [{ onMessage, onClose, onError }] =
        runPromptOverSocket.mock.lastCall;
      const correlation = {
        session_uuid: "local",
        [type === "generate_prompt" ? "generation_id" : "improve_id"]: "run-1",
      };
      const message = (frame) =>
        act(() => onMessage({ type, ...correlation, ...frame }));
      message({ type: "execution_started" });
      message({ status: "running", current_activity, chunk: "preview" });
      return { outcome, message, onClose, onError };
    }

    it.each([
      ["stop", { status: "stopped" }, "rejected"],
      ["runner error", { status: "error", error: "Failed" }, "rejected"],
      [
        "correlated stop",
        {
          type: "error",
          status: "stopped",
          code: "prompt_job_stopped",
          message: "Prompt run stopped",
        },
        "rejected",
      ],
      [
        "correlated failure",
        { type: "error", status: "error", message: "Failed" },
        "rejected",
      ],
      [
        "denial",
        {
          type: "error",
          code: "prompt_job_denied",
          message: "Permission denied",
        },
        "rejected",
      ],
      [
        "final stage",
        { status: "completed", current_activity, chunk: "result" },
        "resolved",
      ],
      ["canonical done", { status: "completed", prompt: "result" }, "resolved"],
    ])(
      "settles on %s without waiting for close or acting on late events",
      async (_case, terminal, expected) => {
        const { outcome, message, onClose, onError } = start();
        message(terminal);
        // Flush the async mutation Promise chain; an ignored terminal stays pending (no timers).
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        expect(await Promise.race([outcome, Promise.resolve("pending")])).toBe(
          expected,
        );
        if (expected === "rejected") {
          expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
          expect(enqueueSnackbar).toHaveBeenCalledWith(
            terminal.message || terminal.error || "Prompt run stopped",
            { variant: terminal.status === "stopped" ? "info" : "error" },
          );
        }
        const toasts = enqueueSnackbar.mock.calls.length;
        message(terminal);
        message({ status: "completed", prompt: "late" });
        act(() => {
          onError("late error");
          onClose({ code: 4002 });
        });
        expect(enqueueSnackbar).toHaveBeenCalledTimes(toasts);
      },
    );
  },
);
