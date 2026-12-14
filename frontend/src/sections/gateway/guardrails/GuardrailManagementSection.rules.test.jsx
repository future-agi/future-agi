import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import GuardrailManagementSection from "./GuardrailManagementSection";

// The real Rules tab edits the saved config; only the save request is mocked.
const { mutate, active } = vi.hoisted(() => ({
  mutate: vi.fn(),
  active: { config: null },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useParams: () => ({ tab: "configuration" }),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: active.config, isLoading: false }),
  useCreateOrgConfig: () => ({ mutate, isPending: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: null, isLoading: false }),
  useToggleGuardrail: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1", isLoading: false }),
}));

vi.mock("./GuardrailAnalyticsTab", () => ({ default: () => null }));
vi.mock("./FeedbackSummaryCard", () => ({ default: () => null }));
vi.mock("./EditGuardrailDialog", () => ({ default: () => null }));

// The nearest ancestor of a card label holding a button is the card's header
// row, which also holds its switch.
const cardFor = (label) => {
  let node = screen.getByText(label);
  while (node && within(node).queryAllByRole("button").length === 0)
    node = node.parentElement;
  return node;
};

const saveAndActivate = () => {
  fireEvent.click(screen.getByRole("button", { name: "Save & Activate" }));
  expect(mutate).toHaveBeenCalledTimes(1);
  return mutate.mock.calls[0][0].guardrails;
};

describe("Rules tab Save & Activate", () => {
  beforeEach(() => {
    mutate.mockReset();
  });

  it("keeps a saved Mask rule's alias name and action when it is switched off", () => {
    active.config = {
      guardrails: {
        checks: {
          "pii-detector": {
            enabled: true,
            action: "mask",
            confidence_threshold: 0.6,
            config: { remediation: "mask" },
          },
        },
      },
    };
    render(<GuardrailManagementSection />);

    fireEvent.click(within(cardFor("PII Detection")).getByRole("checkbox"));
    const guardrails = saveAndActivate();

    expect(guardrails).not.toHaveProperty("checks");
    expect(guardrails.rules).toEqual([
      {
        name: "pii-detector",
        stage: "pre",
        mode: "sync",
        action: "mask",
        threshold: 0.6,
        enabled: false,
        config: { remediation: "mask" },
      },
    ]);
  });

  it("keeps a list rule's threshold when only the timeout changes", () => {
    active.config = {
      guardrails: {
        checks: [
          {
            name: "pii-detector",
            enabled: true,
            action: "block",
            threshold: 0.3,
          },
        ],
      },
    };
    render(<GuardrailManagementSection />);

    fireEvent.change(screen.getByRole("spinbutton", { name: "Timeout (ms)" }), {
      target: { value: "1200" },
    });
    const guardrails = saveAndActivate();

    expect(guardrails.timeout_ms).toBe(1200);
    expect(guardrails.rules).toEqual([
      expect.objectContaining({ name: "pii-detector", threshold: 0.3 }),
    ]);
  });

  it("sends a camelCase timeout as timeout_ms after an unrelated change", () => {
    active.config = {
      guardrails: {
        checks: {
          "keyword-blocklist": {
            enabled: true,
            action: "block",
            config: { words: ["restricted"] },
          },
        },
        timeoutMs: 1500,
      },
    };
    render(<GuardrailManagementSection />);
    expect(
      screen.getByRole("spinbutton", { name: "Timeout (ms)" }).value,
    ).toBe("1500");

    fireEvent.click(screen.getByRole("checkbox", { name: "Fail Open" }));
    const guardrails = saveAndActivate();

    expect(guardrails.fail_open).toBe(true);
    expect(guardrails.timeout_ms).toBe(1500);
    expect(guardrails).not.toHaveProperty("timeoutMs");
  });

  it("sends no timeout when a saved one is cleared", () => {
    active.config = {
      guardrails: {
        checks: {
          "keyword-blocklist": {
            enabled: true,
            action: "block",
            config: { words: ["restricted"] },
          },
        },
        timeout_ms: 2500,
      },
    };
    render(<GuardrailManagementSection />);

    fireEvent.change(screen.getByRole("spinbutton", { name: "Timeout (ms)" }), {
      target: { value: "" },
    });
    const guardrails = saveAndActivate();

    expect(guardrails).not.toHaveProperty("timeout_ms");
    expect(guardrails).not.toHaveProperty("timeoutMs");
    expect(guardrails.rules).toEqual([
      expect.objectContaining({ name: "keyword-blocklist", action: "block" }),
    ]);
  });
});
