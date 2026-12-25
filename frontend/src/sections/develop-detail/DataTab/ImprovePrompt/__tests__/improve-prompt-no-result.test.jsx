/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  runPromptOverSocket: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => "ws://localhost:8000/ws/prompt-stream/?ticket=test",
}));
vi.mock(
  "src/sections/workbench/createPrompt/common",
  async (importOriginal) => ({
    ...(await importOriginal()),
    runPromptOverSocket: (...args) => mocks.runPromptOverSocket(...args),
  }),
);
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [
    { field: "col-prompt", headerName: "Answer", originType: "run_prompt" },
  ],
}));
vi.mock("src/components/prompt-section", () => ({
  PromptSection: () => null,
}));

import ImprovePrompt from "../ImprovePrompt";
import { useImprovePromptStore } from "../../../states";

const lastRun = () => mocks.runPromptOverSocket.mock.lastCall[0];
const said = () => mocks.enqueueSnackbar.mock.calls.map(([words]) => words);
// The frame that ends the stream (agentic_eval/core/llm/llm.py).
const finished = (chunk) => ({
  type: "improve_prompt",
  improve_id: "i1",
  current_activity: "generate_refined_prompt",
  status: "completed",
  chunk,
  chunk_pos: 1,
});
const improve = async (times) => {
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Submit" })).toBeEnabled(),
  );
  fireEvent.change(
    screen.getByPlaceholderText(
      "Enter what would you like to improve in the prompt",
    ),
    { target: { value: "Make it shorter" } },
  );
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() =>
    expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(times),
  );
};

describe("Improve prompt of a dataset when no prompt comes back", () => {
  beforeEach(async () => {
    mocks.enqueueSnackbar.mockReset();
    mocks.get.mockReset().mockResolvedValue({
      data: {
        status: true,
        result: {
          config: {
            name: "Answer",
            messages: [
              { role: "user", content: [{ type: "text", text: "Help me" }] },
            ],
          },
        },
      },
    });
    mocks.post.mockReset().mockResolvedValue({
      data: {
        status: true,
        result: { improvement_suggestions: "State the refund window." },
      },
    });
    mocks.runPromptOverSocket.mockReset().mockImplementation((run) => {
      const socket = { onclose: (event) => run.onClose(event) };
      // The browser reports every close, the page's own too.
      socket.close = () => socket.onclose?.({ code: 1005 });
      return socket;
    });
    useImprovePromptStore.getState().setImprovePrompt({
      id: "col-prompt",
      name: "Answer",
      originType: "run_prompt",
      metadata: {},
    });
  });

  it("says that the connection was lost", async () => {
    render(<ImprovePrompt />);
    await screen.findByDisplayValue("State the refund window.");
    await improve(1);
    act(() => lastRun().onClose({ code: 1006 }));

    expect(said()).toEqual([
      "Connection closed before the prompt was improved. Please try again.",
    ]);
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  });

  it("says nothing when the person leaves meanwhile", async () => {
    const { unmount } = render(<ImprovePrompt />);
    await screen.findByDisplayValue("State the refund window.");
    await improve(1);
    unmount();
    expect(said()).toEqual([]);
  });

  it("keeps the last good answer when the next one is empty", async () => {
    render(<ImprovePrompt />);
    await screen.findByDisplayValue("State the refund window.");
    await improve(1);
    act(() => lastRun().onMessage(finished("Answer briefly.")));
    expect(await screen.findByText("Answer briefly.")).toBeInTheDocument();

    await improve(2);
    mocks.enqueueSnackbar.mockReset();
    act(() => lastRun().onMessage(finished("")));

    expect(said()).toEqual([
      "Prompt improvement returned an empty result. Please try again.",
    ]);
    expect(await screen.findByText("Answer briefly.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
  });
});
