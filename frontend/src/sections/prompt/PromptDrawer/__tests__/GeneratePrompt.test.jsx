import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const axiosMocks = vi.hoisted(() => ({
  post: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: axiosMocks.post },
  endpoints: {
    develop: {
      runPrompt: {
        generatePrompt: "/develop/generate-prompt/",
        updatePrompt: "/develop/update-prompt/",
      },
    },
  },
}));

vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: { formFields: "formFields" },
}));

vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ content }) => <div>{content}</div>,
}));

vi.mock("framer-motion", () => ({
  m: {
    span: ({ children }) => <span>{children}</span>,
  },
}));

import GeneratePrompt from "../GeneratePrompt";

describe("GeneratePrompt", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("keeps Apply disabled when the REST endpoint returns only an async generation_id", async () => {
    axiosMocks.post.mockResolvedValue({
      data: { result: { generation_id: "gen-async-123" } },
    });
    const onApply = vi.fn();

    render(
      <GeneratePrompt
        open
        onClose={vi.fn()}
        onApply={onApply}
        setIsDirty={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText(/Write your Prompt here/i);
    fireEvent.change(input, { target: { value: "Write a support reply" } });
    fireEvent.click(screen.getByRole("button", { name: /generate/i }));

    await waitFor(() => {
      expect(axiosMocks.post).toHaveBeenCalledTimes(1);
    });

    const applyButton = screen.getByRole("button", { name: "Apply" });
    expect(applyButton).toBeDisabled();
    fireEvent.click(applyButton);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("enables Apply and passes the prompt text when result.prompt is returned", async () => {
    axiosMocks.post.mockResolvedValue({
      data: { result: { prompt: "You are a helpful support assistant." } },
    });
    const onApply = vi.fn();

    render(
      <GeneratePrompt
        open
        onClose={vi.fn()}
        onApply={onApply}
        setIsDirty={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText(/Write your Prompt here/i);
    fireEvent.change(input, { target: { value: "Write a support reply" } });
    fireEvent.click(screen.getByRole("button", { name: /generate/i }));

    const applyButton = await screen.findByRole("button", { name: "Apply" });
    await waitFor(() => {
      expect(applyButton).not.toBeDisabled();
    });

    fireEvent.click(applyButton);
    expect(onApply).toHaveBeenCalledWith(
      "You are a helpful support assistant.",
    );
  });
});
