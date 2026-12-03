import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";

import GuardrailConfigTab from "./GuardrailConfigTab";

vi.mock("src/utils/logger", () => ({
  logger: {
    warn: vi.fn(),
  },
}));

// The card is a plain Section panel now; the nearest ancestor holding a button is it.
const closestWithButton = (el) => {
  let node = el;
  while (node && !within(node).queryByRole("button")) node = node.parentElement;
  return node;
};

describe("GuardrailConfigTab", () => {
  it("shows keyword input and saves keyword-blocklist words", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    const keywordBlocklistLabel = screen.getByText("Keyword Blocklist");
    const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

    expect(keywordBlocklistCard).not.toBeNull();

    const editButton = within(keywordBlocklistCard).getByRole("button");
    fireEvent.click(editButton);

    expect(
      await screen.findByText("Configure: Keyword Blocklist"),
    ).toBeInTheDocument();

    const blockedKeywordsInput = screen.getByPlaceholderText(
      "Enter one keyword or phrase per line",
    );

    expect(blockedKeywordsInput).toBeInTheDocument();

    fireEvent.change(blockedKeywordsInput, {
      target: { value: "alpha\nbeta, gamma\nalpha" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onChange).toHaveBeenCalledWith({
      checks: {
        "keyword-blocklist": {
          enabled: true,
          action: "block",
          confidence_threshold: 0.8,
          config: {
            words: ["alpha", "beta", "gamma"],
          },
        },
      },
    });
  });

  it("normalizes existing checks arrays before saving new checks", async () => {
    const onChange = vi.fn();

    render(
      <GuardrailConfigTab
        guardrails={{
          checks: [
            {
              name: "pii-detector",
              enabled: true,
              action: "block",
              config: { entities: ["EMAIL_ADDRESS"] },
            },
          ],
        }}
        onChange={onChange}
      />,
    );

    const keywordBlocklistLabel = screen.getByText("Keyword Blocklist");
    const keywordBlocklistCard = closestWithButton(keywordBlocklistLabel);

    expect(keywordBlocklistCard).not.toBeNull();

    const editButton = within(keywordBlocklistCard).getByRole("button");
    fireEvent.click(editButton);

    const blockedKeywordsInput = await screen.findByPlaceholderText(
      "Enter one keyword or phrase per line",
    );
    fireEvent.change(blockedKeywordsInput, {
      target: { value: "browser_guardrail_keyword" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    const saved = onChange.mock.calls.at(-1)[0];
    expect(saved.checks["0"]).toBeUndefined();
    expect(saved.checks["pii-detection"]).toMatchObject({
      name: "pii-detector",
      _originalName: "pii-detector",
      enabled: true,
    });
    expect(saved.checks["keyword-blocklist"].config.words).toEqual([
      "browser_guardrail_keyword",
    ]);
  });
});

describe("GuardrailConfigTab pipeline timeout", () => {
  const timeoutInput = () =>
    screen.getByRole("spinbutton", { name: "Timeout (ms)" });

  it("shows an empty field labelled as the gateway default when no timeout is set", () => {
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={vi.fn()} />,
    );

    expect(timeoutInput()).toHaveValue(null);
    expect(timeoutInput()).toHaveAttribute("placeholder", "Gateway default");
    expect(screen.queryByDisplayValue("5000")).toBeNull();
  });

  it("does not write a timeout when other settings are saved without one", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    fireEvent.click(screen.getByRole("checkbox", { name: "Fail Open" }));

    const saved = onChange.mock.calls.at(-1)[0];
    expect(saved).not.toHaveProperty("timeout_ms");
    expect(saved).not.toHaveProperty("timeoutMs");
  });

  it.each([{ timeout_ms: 2500 }, { timeoutMs: 1500 }])(
    "shows a configured timeout from %j",
    (settings) => {
      render(
        <GuardrailConfigTab
          guardrails={{ checks: {}, ...settings }}
          onChange={vi.fn()}
        />,
      );

      expect(timeoutInput()).toHaveValue(
        settings.timeout_ms ?? settings.timeoutMs,
      );
    },
  );

  it("saves an edited timeout as a number", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={onChange} />,
    );

    fireEvent.change(timeoutInput(), { target: { value: "3000" } });

    expect(onChange).toHaveBeenCalledWith({ checks: {}, timeout_ms: 3000 });
  });

  it.each([{ timeout_ms: 2500 }, { timeoutMs: 1500 }])(
    "removes the timeout instead of saving 0 when %j is cleared",
    (settings) => {
      const onChange = vi.fn();
      render(
        <GuardrailConfigTab
          guardrails={{ checks: {}, ...settings }}
          onChange={onChange}
        />,
      );

      fireEvent.change(timeoutInput(), { target: { value: "" } });

      expect(onChange).toHaveBeenCalledWith({ checks: {} });
    },
  );
});
