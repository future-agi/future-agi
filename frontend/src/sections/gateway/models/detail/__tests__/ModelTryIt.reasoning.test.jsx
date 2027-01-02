import { injectReasoningEffortIntoSnippets, reasoningEffortCapabilities } from "../tryParams";
import { fireEvent } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor, within } from "src/utils/test-utils";
import ModelTryIt from "../ModelTryIt";
import TryParameters from "../TryParameters";

const mocks = vi.hoisted(() => ({
  streamGatewayTest: vi.fn(),
  sendGatewayTest: vi.fn(),
}));

vi.mock("../../../components/gateway-test-request", async (original) => ({
  ...(await original()),
  streamGatewayTest: (...args) => mocks.streamGatewayTest(...args),
  sendGatewayTest: (...args) => mocks.sendGatewayTest(...args),
}));

vi.mock("../../../hooks/useGatewayReadOnly", () => ({
  useGatewayReadOnly: () => false,
}));

const CLAUDE_ROW = {
  id: "anthropic/claude-opus-4-6",
  name: "Claude Opus 4.6",
  vendorName: "Anthropic",
  vendorSlug: "anthropic",
  access: "managed",
  providerAccessState: "ready",
  model: {
    id: "anthropic/claude-opus-4-6",
    supported_parameters: ["temperature", "max_tokens", "reasoning_effort"],
  },
};

const GPT4O_ROW = {
  id: "openai/gpt-4o",
  name: "GPT-4o",
  vendorName: "OpenAI",
  vendorSlug: "openai",
  access: "byok",
  providerAccessState: "ready",
  model: {
    id: "openai/gpt-4o",
    supported_parameters: ["temperature", "max_tokens", "top_p"],
  },
};

const GEMINI_ROW = {
  id: "google/gemini-2.5-pro",
  name: "Gemini 2.5 Pro",
  vendorName: "Google",
  vendorSlug: "google",
  access: "managed",
  providerAccessState: "ready",
  model: {
    id: "google/gemini-2.5-pro",
    supported_parameters: ["temperature", "max_tokens", "reasoning_effort"],
  },
};

describe("ModelTryIt inline ThinkingLevelPill & Compare UnifiedModelPicker", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.streamGatewayTest.mockResolvedValue([
      {
        event: "result",
        data: {
          status: 200,
          body: {
            model: "anthropic/claude-opus-4-6",
            choices: [{ message: { content: "Done." } }],
            usage: { prompt_tokens: 10, completion_tokens: 5 },
          },
        },
      },
    ]);
  });

  it("shows ThinkingLevelPill for reasoning models, forwards reasoning_effort, and omits it on Auto", async () => {
    const user = userEvent.setup();
    render(
      <ModelTryIt
        gatewayId="gw-1"
        row={CLAUDE_ROW}
        catalogRows={[CLAUDE_ROW, GPT4O_ROW, GEMINI_ROW]}
      />,
    );

    const pill = screen.getByTestId("try-thinking-level-pill");
    expect(pill).toHaveTextContent("Thinking: Auto");

    await user.click(pill);
    await user.click(screen.getByTestId("thinking-level-option-max"));
    expect(screen.getByTestId("try-thinking-level-pill")).toHaveTextContent(
      "Thinking: Max",
    );

    await user.type(screen.getByTestId("try-prompt-input"), "Solve 2+2");
    await user.click(screen.getByTestId("try-run-btn"));

    await waitFor(() => expect(mocks.streamGatewayTest).toHaveBeenCalled());
    const [, sentBody] = mocks.streamGatewayTest.mock.calls[0];
    expect(sentBody.reasoning_effort).toBe("max");

    mocks.streamGatewayTest.mockClear();
    await user.click(screen.getByTestId("try-thinking-level-pill"));
    await user.click(screen.getByTestId("thinking-level-option-auto"));
    await user.click(screen.getByTestId("try-run-btn"));

    await waitFor(() => expect(mocks.streamGatewayTest).toHaveBeenCalled());
    const [, autoBody] = mocks.streamGatewayTest.mock.calls[0];
    expect(autoBody.reasoning_effort).toBeUndefined();
  });

  it("hides ThinkingLevelPill for non-reasoning models", () => {
    render(
      <ModelTryIt
        gatewayId="gw-1"
        row={GPT4O_ROW}
        catalogRows={[CLAUDE_ROW, GPT4O_ROW]}
      />,
    );
    expect(
      screen.queryByTestId("try-thinking-level-pill"),
    ).not.toBeInTheDocument();
  });

  it("uses UnifiedModelPicker with Inline Provider Chips for Compare with while keeping compare-model-select value", async () => {
    const user = userEvent.setup();
    render(
      <ModelTryIt
        gatewayId="gw-1"
        row={CLAUDE_ROW}
        catalogRows={[CLAUDE_ROW, GPT4O_ROW, GEMINI_ROW]}
      />,
    );

    await user.click(screen.getByTestId("compare-mode-toggle"));
    expect(screen.getByTestId("compare-model-select").value).toBe(
      "openai/gpt-4o",
    );

    await user.click(screen.getByTestId("compare-model-picker-trigger"));
    const chipsBar = screen.getByTestId("provider-chips-bar");
    await user.click(within(chipsBar).getByTestId("provider-chip-google"));
    await user.click(
      screen.getByTestId("model-picker-row-google/gemini-2.5-pro"),
    );

    expect(screen.getByTestId("compare-model-select").value).toBe(
      "google/gemini-2.5-pro",
    );
  });
});

describe("TryParameters ThinkingLevelPill", () => {
  it("renders enabled ThinkingLevelPill for reasoning models and disabled pill for non-reasoning", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const { rerender } = render(
      <TryParameters row={CLAUDE_ROW} values={{}} onChange={onChange} />,
    );

    const pill = screen.getByTestId("try-parameters-thinking-pill");
    expect(pill).not.toBeDisabled();
    await user.click(pill);
    await user.click(screen.getByTestId("thinking-level-option-high"));
    expect(onChange).toHaveBeenCalledWith({ reasoning_effort: "high" });

    rerender(<TryParameters row={GPT4O_ROW} values={{}} onChange={onChange} />);
    expect(screen.getByTestId("try-parameters-thinking-pill")).toBeDisabled();
  });

  it("reads #18566 supports_reasoning & reasoning_levels from row.model for custom model IDs and wires reasoning_effort into View API modal (P2-1)", async () => {
    const onUseRequest = vi.fn();
    const customRow = {
      id: "acme/custom-thinker-v9",
      name: "Custom Thinker v9",
      vendor: "acme",
      vendorName: "Acme",
      model: {
        id: "acme/custom-thinker-v9",
        supports_reasoning: true,
        reasoning_levels: ["low", "high"],
        supported_parameters: ["temperature", "max_tokens"],
      },
    };
    const compareRows = [
      customRow,
      {
        id: "acme/custom-compare-v2",
        name: "Custom Compare v2",
        vendor: "openai",
        vendorName: "OpenAI",
        access: "managed",
        providerAccessState: "ready",
        model: {
          id: "acme/custom-compare-v2",
          supports_reasoning: true,
          reasoning_levels: ["low", "medium"],
        },
      },
    ];
    render(
      <ModelTryIt
        row={customRow}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable
        catalogRows={compareRows}
        onUseRequest={onUseRequest}
      />,
    );
    // Thinking pill must render from row.model capabilities even though model ID isn't in static heuristic table
    const pill = screen.getByTestId("try-thinking-level-pill");
    fireEvent.click(pill);
    fireEvent.click(screen.getByTestId("thinking-level-option-high"));

    fireEvent.click(screen.getByTestId("view-api-request-btn"));
    expect(screen.getByText(/reasoning_effort/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open in API tab" }));
    expect(onUseRequest).toHaveBeenCalledWith(
      expect.objectContaining({
        model: "acme/custom-thinker-v9",
        reasoning_effort: "high",
      }),
    );
  });


  it("forwards row.model object into resolveModelReasoningCapabilities in tryParams.js (P2-5) and injects --reasoning-effort into Omega CLI snippet (P2-6)", () => {
    const caps = reasoningEffortCapabilities({
      id: "acme/custom-reasoner-v1",
      model: {
        id: "acme/custom-reasoner-v1",
        supports_reasoning: true,
        reasoning_levels: ["low", "high"],
      },
    });
    expect(caps).toEqual({
      supportsReasoning: true,
      levels: ["low", "high"],
    });

    const patched = injectReasoningEffortIntoSnippets(
      {
        cli: {
          label: "Omega CLI",
          code: "omega chat --model 'futureagi:openai/o3' \\\n  'hi'",
        },
      },
      "high",
    );
    expect(patched.cli.code).toContain("--reasoning-effort high");
  });

});
