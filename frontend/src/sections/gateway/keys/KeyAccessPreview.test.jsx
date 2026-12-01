import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import KeyAccessPreview from "./KeyAccessPreview";

const { previewState, previewCalls } = vi.hoisted(() => ({
  previewState: { value: null },
  previewCalls: [],
}));

vi.mock("./hooks/useApiKeys", () => ({
  useKeyAccessPreview: (args) => {
    previewCalls.push(args);
    return previewState.value;
  },
}));

const renderPreview = () =>
  render(
    <KeyAccessPreview
      keyId="key-uuid"
      allowedModels={["claude-*", "-*opus*"]}
      allowedProviders={["-openai"]}
    />,
  );

const loaded = (data) => ({
  data,
  isLoading: false,
  isError: false,
  error: null,
});

describe("KeyAccessPreview", () => {
  beforeEach(() => {
    previewCalls.length = 0;
    previewState.value = loaded(undefined);
  });

  it("previews the rules being edited, not the saved ones", () => {
    renderPreview();

    expect(previewCalls.at(-1)).toEqual({
      keyId: "key-uuid",
      allowedModels: ["claude-*", "-*opus*"],
      allowedProviders: ["-openai"],
    });
  });

  it("shows deny counts from the key's recent requests", () => {
    previewState.value = loaded({
      windowDays: 7,
      totalRequests: 6,
      deniedRequests: 4,
      deniedModels: [
        { model: "claude-opus-4", count: 3 },
        { model: "gpt-4o", count: 1 },
      ],
      deniedProviders: [{ provider: "openai", count: 1 }],
    });

    renderPreview();

    expect(
      screen.getByText(/4 of 6 requests from this key in the last 7 days/i),
    ).toBeInTheDocument();
    expect(screen.getByText("claude-opus-4 (3)")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o (1)")).toBeInTheDocument();
    expect(screen.getByText("openai (1)")).toBeInTheDocument();
  });

  it("says when nothing recent would be denied", () => {
    previewState.value = loaded({
      windowDays: 7,
      totalRequests: 6,
      deniedRequests: 0,
      deniedModels: [],
      deniedProviders: [],
    });

    renderPreview();

    expect(
      screen.getByText(/None of the 6 requests from this key/i),
    ).toBeInTheDocument();
  });

  it("says when the key has no recent requests", () => {
    previewState.value = loaded({
      windowDays: 7,
      totalRequests: 0,
      deniedRequests: 0,
      deniedModels: [],
      deniedProviders: [],
    });

    renderPreview();

    expect(
      screen.getByText(/No requests from this key in the last 7 days/i),
    ).toBeInTheDocument();
  });

  it("does not show the previous rules' result while the new one loads", () => {
    previewState.value = {
      ...loaded({
        windowDays: 7,
        totalRequests: 6,
        deniedRequests: 0,
        deniedModels: [],
        deniedProviders: [],
      }),
      isPlaceholderData: true,
    };

    renderPreview();

    expect(
      screen.getByText(/Checking this key's recent requests/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/None of the 6 requests from this key/i),
    ).not.toBeInTheDocument();
  });

  it("shows why a rule cannot be previewed", () => {
    previewState.value = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: {
        message: "allowed_models: Pattern '--opus' has more than one leading '-'",
      },
    };

    renderPreview();

    expect(screen.getByText(/more than one leading/i)).toBeInTheDocument();
  });
});
