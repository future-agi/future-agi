import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import {
  hasCredentialFields,
  partnerConfigured,
} from "../guardrails/catalog";
import { PARTNER_CHECKS_A } from "../guardrails/catalog/partner-checks-a";
import TestResult from "../guardrails/test/TestResult";

vi.mock("src/routes/components", () => ({
  RouterLink: ({ href, children, ...rest }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

const byName = Object.fromEntries(PARTNER_CHECKS_A.map((c) => [c.name, c]));

describe("gateway guardrail credential-free switches & test result logging state", () => {
  it("treats mcp-security as ready to enable without credentials", () => {
    const meta = byName["mcp-security"];
    expect(hasCredentialFields(meta)).toBe(false);
    expect(partnerConfigured(meta, undefined)).toBe(true);
    expect(partnerConfigured(meta, { enabled: false, config: {} })).toBe(true);
  });

  it("treats tool-permissions as ready once tools are set without requiring credentials", () => {
    const meta = byName["tool-permissions"];
    expect(hasCredentialFields(meta)).toBe(false);
    expect(partnerConfigured(meta, { enabled: false, config: {} })).toBe(false);
    expect(
      partnerConfigured(meta, { enabled: false, config: { tools: "db_*" } }),
    ).toBe(true);
  });

  it("hides the request log link on TestResult when loggingOff is true", () => {
    const result = {
      outcome: "passed",
      statusCode: 200,
      requestId: "req-123",
      model: "gpt-4o-mini",
      provider: "openai",
      latencyMs: 120,
      cost: 0.001,
      checks: [],
      headers: {},
    };

    const { rerender } = render(
      <MemoryRouter>
        <TestResult result={result} loggingOff={false} />
      </MemoryRouter>,
    );
    expect(screen.getByText("Open the request log")).toBeInTheDocument();

    rerender(
      <MemoryRouter>
        <TestResult result={result} loggingOff />
      </MemoryRouter>,
    );
    expect(screen.queryByText("Open the request log")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Request logging is off, so this test was not saved to Logs.",
      ),
    ).toBeInTheDocument();
  });
});
