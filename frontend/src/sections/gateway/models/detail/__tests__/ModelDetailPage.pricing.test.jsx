import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { endpoints } from "src/utils/axios";
import { modelPath } from "../../modelLinks";
import {
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../../test-fixtures/harness";
import ModelDetailPage from "../ModelDetailPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const streamMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("../../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: {
      id: "default",
      baseUrl: "http://localhost:28490/v1",
      delegatedPlaygroundAvailable: true,
    },
    baseUrl: "http://localhost:28490/v1",
    hosted: false,
    deploymentModeConfirmed: true,
    retryDeploymentMode: vi.fn(),
  }),
}));
vi.mock("ag-grid-react", async () => {
  const { MockAgGrid } = await import("../../../mcp/testing/agGridMock");
  return { AgGridReact: MockAgGrid };
});
vi.mock("../../../components/gateway-test-request", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    streamGatewayTest: (...args) => streamMock(...args),
  };
});

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
  streamMock.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("ModelDetailPage self-hosted gateway pricing and Try It Compare", () => {
  it("shows gateway pricing on Overview when managed models are off and Not reported when absent", async () => {
    const gw = endpoints.gateway;
    const responses = demoResponses(endpoints, {
      [gw.managedModels]: { status: true, result: { available: false, enabled: false } },
      [gw.providers("default")]: {
        status: true,
        result: {
          providers: [
            {
              id: "openrouter",
              name: "openrouter",
              display_name: "OpenRouter",
              pushed: true,
              models: ["anthropic/claude-haiku-4.5", "vendor/unpriced-model"],
            },
          ],
          gateway_models: [
            {
              id: "anthropic/claude-haiku-4.5",
              owned_by: "openrouter",
              pricing: { input_per_m_tokens: 1, output_per_m_tokens: 5 },
              max_input_tokens: 200000,
              max_output_tokens: 8192,
            },
          ],
        },
      },
    });
    api.get.mockImplementation(answerFrom(responses));

    renderModelsAt(
      modelPath("openrouter/anthropic/claude-haiku-4.5"),
      <ModelDetailPage />,
    );

    expect(await screen.findByText("$1 / $5")).toBeInTheDocument();
    expect(screen.getByText("Gateway pricing")).toBeInTheDocument();
    expect(await contractFailures(api)).toEqual([]);

    cleanup();
    renderModelsAt(
      modelPath("openrouter/vendor/unpriced-model"),
      <ModelDetailPage />,
    );
    expect(await screen.findByText("Overview")).toBeInTheDocument();
    expect(screen.queryByText("Gateway pricing")).toBeNull();
    expect(screen.getAllByText("Not reported").length).toBeGreaterThanOrEqual(2);
  });

  it("populates Try It Compare strictly from org/catalog routable models with gateway prices and dash cost without a quote", async () => {
    const gw = endpoints.gateway;
    const responses = demoResponses(endpoints, {
      [gw.managedModels]: { status: true, result: { available: false, enabled: false } },
      [gw.providers("default")]: {
        status: true,
        result: {
          providers: [
            {
              id: "openrouter",
              name: "openrouter",
              display_name: "OpenRouter",
              pushed: true,
              models: ["anthropic/claude-haiku-4.5", "openai/gpt-4o-mini"],
            },
          ],
          gateway_models: [
            {
              id: "anthropic/claude-haiku-4.5",
              owned_by: "openrouter",
              pricing: { input_per_m_tokens: 1, output_per_m_tokens: 5 },
            },
            {
              id: "openai/gpt-4o-mini",
              owned_by: "openrouter",
              pricing: { input_per_m_tokens: 0.42, output_per_m_tokens: 1.68 },
            },
          ],
        },
      },
    });
    api.get.mockImplementation(answerFrom(responses));

    streamMock.mockImplementation(async (_gw, _body, { onEvents }) => {
      const events = [
        { event: "delta", data: { content: "hello" } },
        {
          event: "done",
          data: { usage: { prompt_tokens: 1000000, completion_tokens: 1000000 } },
        },
      ];
      onEvents(events);
      return events;
    });

    renderModelsAt(
      modelPath("openrouter/anthropic/claude-haiku-4.5", "try"),
      <ModelDetailPage />,
    );

    const toggle = await screen.findByTestId("compare-mode-toggle");
    expect(toggle).not.toBeDisabled();
    await userEvent.click(toggle);

    const select = await screen.findByTestId("compare-model-select");
    expect(select.value).toBe("openrouter/openai/gpt-4o-mini");
    expect(screen.queryByText(/x-ai\/grok-4\.6/)).toBeNull();
    expect(screen.queryByText(/deepseek\/deepseek-r1/)).toBeNull();

    cleanup();
    api.get.mockImplementation(
      answerFrom(
        demoResponses(endpoints, {
          [gw.managedModels]: { status: true, result: { available: false, enabled: false } },
          [gw.providers("default")]: {
            status: true,
            result: {
              providers: [
                {
                  id: "openrouter",
                  name: "openrouter",
                  pushed: true,
                  models: ["anthropic/claude-haiku-4.5"],
                },
              ],
              gateway_models: [
                { id: "anthropic/claude-haiku-4.5", owned_by: "openrouter" },
              ],
            },
          },
        }),
      ),
    );

    renderModelsAt(
      modelPath("openrouter/anthropic/claude-haiku-4.5", "try"),
      <ModelDetailPage />,
    );
    const lonelyToggle = await screen.findByTestId("compare-mode-toggle");
    expect(lonelyToggle).toBeDisabled();

    fireEvent.change(screen.getByTestId("try-prompt-input"), {
      target: { value: "hi" },
    });
    fireEvent.click(screen.getByTestId("try-run-btn"));
    await waitFor(() => {
      const bar = screen.getByTestId("try-telemetry-bar");
      expect(bar).toHaveTextContent("Est. Cost—");
      expect(bar.textContent).not.toContain("$0.0000");
    });
  });
});
