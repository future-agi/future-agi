import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import ModelOverview from "../ModelOverview";
import ModelTryIt from "../ModelTryIt";
import { pricingRows } from "../modelFacts";

const streamMock = vi.fn();

vi.mock("../ModelHealth", () => ({ default: () => null }));
vi.mock("../../../components/gateway-test-request", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    streamGatewayTest: (...args) => streamMock(...args),
  };
});

describe("ModelOverview honest telemetry and pricing", () => {
  beforeEach(() => {
    streamMock.mockReset();
  });

  it("renders honest empty states with zero fabricated latency, uptime, or context defaults", () => {
    const row = {
      id: "openrouter/openai/gpt-6.2-sol",
      name: "GPT-6.2 Sol",
      vendorName: "OpenRouter",
      type: "chat",
      capabilities: [],
      ownRoutes: [],
      accessReason: "",
      model: {
        id: "openrouter/openai/gpt-6.2-sol",
        provider: "openrouter",
      },
    };

    const { container } = render(
      <MemoryRouter>
        <ModelOverview row={row} baseUrl="http://localhost:8090/v1" />
      </MemoryRouter>,
    );

    const text = container.textContent;
    expect(text).not.toContain("~480");
    expect(text).not.toContain("99.98%");
    expect(text).not.toContain("200K");
    expect(text).not.toContain("32K");
    expect(text).not.toContain("gateway.futureagi.com");
    expect(text).not.toContain("fagi_live_");
    // No first-token time was sent: no tile, and nothing said about traffic,
    // which only Live health knows.
    expect(screen.queryByText("No live traffic yet")).toBeNull();
    expect(screen.queryByText("Median TTFT")).toBeNull();
    expect(screen.getAllByText("Not reported").length).toBeGreaterThanOrEqual(3);
  });

  it("binds real pricing from gateway pricing.input_per_m_tokens and real median_ttft_ms", () => {
    const row = {
      id: "openrouter/anthropic/claude-haiku-4.5",
      name: "Claude Haiku 4.5",
      vendorName: "Anthropic",
      type: "chat",
      context: 200000,
      maxOutput: 8192,
      capabilities: ["tools"],
      ownRoutes: [],
      accessReason: "",
      model: {
        id: "openrouter/anthropic/claude-haiku-4.5",
        provider: "anthropic",
        median_ttft_ms: 312,
        pricing: {
          input_per_m_tokens: 1,
          output_per_m_tokens: 5,
        },
      },
    };

    render(
      <MemoryRouter>
        <ModelOverview row={row} baseUrl="http://localhost:8090/v1" />
      </MemoryRouter>,
    );

    expect(screen.getByText("$1 / $5")).toBeInTheDocument();
    expect(screen.getByText("312 ms")).toBeInTheDocument();
    expect(screen.getByText("Measured from gateway traffic")).toBeInTheDocument();

    expect(pricingRows(row.model, { sold: false })).toEqual([
      { label: "Input", provider: 1, managed: null },
      { label: "Output", provider: 5, managed: null },
    ]);
  });

  it("streams Django SSE delta.content events and hides telemetry on failed requests", async () => {
    const row = {
      id: "openrouter/anthropic/claude-haiku-4.5",
      name: "Claude Haiku 4.5",
      vendorName: "Anthropic",
      model: {
        pricing: { input_per_m_tokens: 1, output_per_m_tokens: 5 },
      },
    };

    streamMock.mockImplementationOnce(async (_gw, _body, { onEvents }) => {
      const events = [
        { event: "delta", data: { content: "TRYIT-" } },
        { event: "delta", data: { content: "OK" } },
        { event: "done", data: { usage: { prompt_tokens: 10, completion_tokens: 2 } } },
      ];
      onEvents(events);
      return events;
    });

    render(
      <ModelTryIt
        row={row}
        gatewayId="gw-1"
        baseUrl="http://localhost:8090/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );

    fireEvent.change(screen.getByTestId("try-prompt-input"), {
      target: { value: "Reply with TRYIT-OK" },
    });
    fireEvent.click(screen.getByTestId("try-run-btn"));

    await waitFor(() => {
      expect(screen.getByText("TRYIT-OK")).toBeInTheDocument();
    });
    expect(screen.getByTestId("try-telemetry-bar")).toHaveTextContent(
      "10 in / 2 out",
    );

    // Next request fails with raw nginx HTML: must sanitize message and hide telemetry.
    streamMock.mockRejectedValueOnce(
      new Error("<html><head><title>405 Not Allowed</title></head><body>nginx</body></html>"),
    );
    fireEvent.click(screen.getByTestId("try-regenerate-btn"));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Gateway playground request failed (405 Not Allowed).",
      );
    });
    expect(screen.getByRole("alert").textContent).not.toContain("<html>");
    expect(screen.queryByTestId("try-telemetry-bar")).toBeNull();
  });
});
