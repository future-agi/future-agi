import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import GuardrailConfigTab from "../GuardrailConfigTab";

vi.mock("src/utils/logger", () => ({
  logger: { warn: vi.fn() },
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

describe("GuardrailConfigTab built-in toggle setup guard", () => {
  it("opens settings instead of enabling Topic restriction when no topics are set", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    const card = screen.getByText("Topic restriction").closest(".MuiCard-root");
    fireEvent.click(
      within(/** @type {HTMLElement} */ (card)).getByRole("checkbox"),
    );

    expect(onChange).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Configure: Topic restriction"),
    ).toBeInTheDocument();
  });

  it("opens settings instead of enabling Keyword blocklist when no keywords are set", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    const card = screen.getByText("Keyword blocklist").closest(".MuiCard-root");
    fireEvent.click(
      within(/** @type {HTMLElement} */ (card)).getByRole("checkbox"),
    );

    expect(onChange).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Configure: Keyword blocklist"),
    ).toBeInTheDocument();
  });

  it("opens settings instead of enabling Script detection when allowed_scripts is empty", async () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "language-detection": {
              enabled: false,
              action: "block",
              config: { allowed_scripts: [] },
            },
          },
        }}
        onChange={onChange}
      />,
    );

    const card = screen.getByText("Script detection").closest(".MuiCard-root");
    fireEvent.click(
      within(/** @type {HTMLElement} */ (card)).getByRole("checkbox"),
    );

    expect(onChange).not.toHaveBeenCalled();
    expect(
      await screen.findByText("Configure: Script detection"),
    ).toBeInTheDocument();
  });

  it("enables a stored Topic restriction check directly when topics are already configured", () => {
    const stored = {
      enabled: false,
      action: "block",
      confidence_threshold: 0.8,
      config: {
        forbidden_topics: [{ name: "billing", keywords: ["alpha"] }],
      },
    };
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{ checks: { "topic-restriction": stored } }}
        onChange={onChange}
      />,
    );

    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Turn Topic restriction on or off",
      }),
    );

    expect(onChange).toHaveBeenCalledWith({
      checks: {
        "topic-restriction": {
          ...stored,
          enabled: true,
        },
      },
    });
  });

  it("turns PII detection on as a new rule, and an old one as it was", () => {
    const toggled = (checks) => {
      const onChange = vi.fn();
      const { unmount } = render(
        <GuardrailConfigTab
          guardrails={{ pipeline_mode: "sequential", fail_open: true, checks }}
          onChange={onChange}
        />,
      );
      const card = screen.getByText("PII detection").closest(".MuiCard-root");
      fireEvent.click(
        within(/** @type {HTMLElement} */ (card)).getByRole("checkbox"),
      );
      unmount();
      return onChange.mock.calls[0][0];
    };
    expect(toggled({})).toEqual({
      pipeline_mode: "sequential",
      fail_open: true,
      checks: {
        "pii-detection": {
          enabled: true,
          action: "block",
          confidence_threshold: 0.8,
          config: { international_formats: true },
        },
      },
    });
    const old = {
      enabled: false,
      action: "warn",
      config: { entities: ["phone"] },
    };
    const other = { enabled: true, action: "block" };
    expect(
      toggled({ "pii-detection": old, "secret-detection": other }),
    ).toEqual({
      pipeline_mode: "sequential",
      fail_open: true,
      checks: {
        "pii-detection": { ...old, enabled: true },
        "secret-detection": other,
      },
    });
  });
});
