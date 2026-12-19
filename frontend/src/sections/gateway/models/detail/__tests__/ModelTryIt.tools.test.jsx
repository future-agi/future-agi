import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

import { gatewayTestBody } from "../../../components/gateway-test-request";
import ModelTryIt, { SAMPLE_WEATHER_TOOL } from "../ModelTryIt";

const streamMock = vi.fn();
const sendMock = vi.fn();

vi.mock("../../../components/gateway-test-request", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    streamGatewayTest: (...args) => streamMock(...args),
    sendGatewayTest: (...args) => sendMock(...args),
  };
});

describe("gatewayTestBody & ModelTryIt tools wiring", () => {
  beforeEach(() => {
    streamMock.mockReset();
    sendMock.mockReset();
    streamMock.mockResolvedValue([
      {
        event: "result",
        data: {
          status_code: 200,
          body: {
            model: "openai/gpt-4o-mini",
            choices: [
              {
                message: {
                  content: "",
                  tool_calls: [
                    {
                      id: "call_1",
                      type: "function",
                      function: {
                        name: "get_weather",
                        arguments: '{"location":"Tokyo, Japan","unit":"celsius"}',
                      },
                    },
                  ],
                },
              },
            ],
          },
        },
      },
    ]);
  });

  it("includes tools and tool_choice in gatewayTestBody when tools are provided", () => {
    const withTools = gatewayTestBody({
      prompt: "Weather in Tokyo?",
      model: "openai/gpt-4o-mini",
      tools: [SAMPLE_WEATHER_TOOL],
      toolChoice: "auto",
    });
    expect(withTools.tools).toEqual([SAMPLE_WEATHER_TOOL]);
    expect(withTools.tool_choice).toBe("auto");

    const withoutTools = gatewayTestBody({
      prompt: "Hello",
      model: "openai/gpt-4o-mini",
    });
    expect(withoutTools.tools).toBeUndefined();
    expect(withoutTools.tool_choice).toBeUndefined();
  });

  it("sends tools and tool_choice when Live JSON Tool Call starter is clicked", async () => {
    const row = {
      id: "openai/gpt-4o-mini",
      name: "GPT-4o Mini",
      vendorName: "OpenAI",
      model: { input_per_mtok: 0.15, output_per_mtok: 0.6 },
    };

    render(
      <ModelTryIt
        row={row}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );

    const starterBtn = screen.getByText(/Live JSON Tool Call/i);
    fireEvent.click(starterBtn);

    await waitFor(() => {
      expect(streamMock).toHaveBeenCalledTimes(1);
    });

    const [gwId, body] = streamMock.mock.calls[0];
    expect(gwId).toBe("gw-1");
    expect(Array.isArray(body.tools)).toBe(true);
    expect(body.tools[0]?.function?.name).toBe("get_weather");
    expect(body.tool_choice).toBe("auto");
  });

  it("renders starter prompts, tool call header, and run CTA in sentence case without emoji or arrows", async () => {
    const row = {
      id: "openai/gpt-4o-mini",
      name: "GPT-4o Mini",
      vendorName: "OpenAI",
      model: { input_per_mtok: 0.15, output_per_mtok: 0.6 },
    };

    render(
      <ModelTryIt
        row={row}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );

    for (const label of [
      "Explain & optimize code",
      "Live JSON tool call",
      "Multi-step reasoning",
      "Structured JSON extract",
    ]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }

    const runBtn = screen.getByTestId("try-run-btn");
    expect(runBtn).toHaveTextContent("Stream live");
    expect(runBtn.textContent).not.toMatch(/[→←⚡🔧🧠📄]/u);

    fireEvent.click(screen.getByText("Live JSON tool call"));

    const toolHeader = await screen.findByText("Parsed tool calls (1)");
    expect(toolHeader.textContent).not.toMatch(/[→←⚡🔧🧠📄]/u);
  });
});
