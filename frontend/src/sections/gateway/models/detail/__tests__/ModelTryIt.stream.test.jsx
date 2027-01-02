import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import axios, { endpoints } from "src/utils/axios";
import { ACCESS } from "../../catalogRows";
import { buildChatRequestSnapshot } from "../../requestSnapshot";
import ModelTryIt, { SAMPLE_WEATHER_TOOL } from "../ModelTryIt";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
    },
  };
});

function sseFrame(event, data) {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

const MODEL_ROW = {
  id: "openai/gpt-4o-mini",
  name: "GPT-4o Mini",
  vendorName: "OpenAI",
  model: { input_per_mtok: 0.15, output_per_mtok: 0.6 },
};

describe("ModelTryIt unmocked streamGatewayTest SSE relay", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("streams Django-shaped split tool-call SSE chunks through unmocked streamGatewayTest into Parsed tool calls", async () => {
    const frame1 =
      sseFrame("meta", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
      }) +
      sseFrame("delta", {
        tool_calls: [
          {
            index: 0,
            id: "call_weather_1",
            type: "function",
            function: { name: "get_weather", arguments: "" },
          },
        ],
      });
    const frame2 = sseFrame("delta", {
      tool_calls: [
        {
          index: 0,
          function: { arguments: '{"location":"Tokyo, ' },
        },
      ],
    });
    const frame3 =
      sseFrame("delta", {
        tool_calls: [
          {
            index: 0,
            function: { arguments: 'Japan","unit":"celsius"}' },
          },
        ],
      }) +
      sseFrame("done", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
        finish_reason: "tool_calls",
        usage: { prompt_tokens: 42, completion_tokens: 19 },
      });

    axios.post.mockImplementation(async (_url, _body, config) => {
      let accumulated = "";
      for (const piece of [frame1, frame2, frame3]) {
        accumulated += piece;
        config?.onDownloadProgress?.({
          event: { target: { responseText: accumulated } },
        });
      }
      return { data: accumulated };
    });

    render(
      <ModelTryIt
        row={MODEL_ROW}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );

    fireEvent.click(screen.getByText("Live JSON tool call"));

    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(endpoints.gateway.testPlaygroundStream("gw-1"));
    expect(body.tools).toEqual([SAMPLE_WEATHER_TOOL]);
    expect(body.tool_choice).toBe("auto");

    const toolPanel = await screen.findByTestId("try-tool-calls");
    expect(toolPanel).toHaveTextContent("Parsed tool calls (1)");
    expect(toolPanel).toHaveTextContent("get_weather");
    expect(toolPanel).toHaveTextContent("Tokyo, Japan");
    expect(toolPanel).toHaveTextContent("celsius");

    // Footer names only the attached tool.
    expect(
      screen.getByText(
        "Tools attached: get_weather · Live Gateway SSE · Streamed answers are never cached",
      ),
    ).toBeInTheDocument();

    // Real TTFT and usage metrics are shown.
    const telemetry = screen.getByTestId("try-telemetry-bar");
    expect(telemetry).toHaveTextContent(/TTFT\s*\d+ ms/);
    expect(telemetry).toHaveTextContent("42 in / 19 out");
  });

  it.each(["mouse", "{Enter}", " "])(
    "ends the answer with Stop (%s), keeps its text and sends nothing more",
    async (press) => {
      axios.post.mockImplementation((_url, _body, config) => {
        config.onDownloadProgress({
          event: {
            target: {
              responseText:
                sseFrame("meta", { status_code: 200, model: MODEL_ROW.id }) +
                sseFrame("delta", { content: "Ferns like shade." }),
            },
          },
        });
        return new Promise((_resolve, reject) => {
          config.signal.addEventListener("abort", () =>
            reject(
              Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }),
            ),
          );
        });
      });
      render(
        <ModelTryIt
          row={MODEL_ROW}
          gatewayId="gw-1"
          baseUrl="https://gateway.example.test/v1"
          delegatedPlaygroundAvailable={true}
        />,
      );
      await userEvent.type(
        screen.getByTestId("try-prompt-input"),
        "A guide for ferns",
      );
      await userEvent.click(screen.getByTestId("try-run-btn"));
      const stop = await screen.findByTestId("try-stop-btn");
      if (press === "mouse") await userEvent.click(stop);
      else {
        stop.focus();
        await userEvent.keyboard(press);
      }

      const run = await screen.findByTestId("try-run-btn");
      expect(run).toBeEnabled();
      // A browser ends the click on the button as React has left it: were it the
      // same one, now of type submit, it would send the form. jsdom does not do
      // that, so the test asks for another button.
      expect(run).not.toBe(stop);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][2].signal.aborted).toBe(true);
      expect(screen.getByText("Ferns like shade.")).toBeInTheDocument();
    },
  );

  it("streams plain text deltas with real TTFT and omits tool names from footer when tools are disabled", async () => {
    const chunk1 =
      sseFrame("meta", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
      }) + sseFrame("delta", { content: "Hello " });
    const chunk2 =
      sseFrame("delta", { content: "from gateway!" }) +
      sseFrame("done", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
        finish_reason: "stop",
        usage: { prompt_tokens: 12, completion_tokens: 6 },
      });

    axios.post.mockImplementation(async (_url, _body, config) => {
      let accumulated = "";
      for (const piece of [chunk1, chunk2]) {
        accumulated += piece;
        config?.onDownloadProgress?.({
          event: { target: { responseText: accumulated } },
        });
      }
      return { data: accumulated };
    });

    render(
      <ModelTryIt
        row={MODEL_ROW}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );

    const input = screen.getByTestId("try-prompt-input");
    fireEvent.change(input, { target: { value: "Say hello" } });
    fireEvent.click(screen.getByTestId("try-run-btn"));

    await waitFor(() => {
      expect(screen.getByTestId("try-pane-primary")).toHaveTextContent(
        "Hello from gateway!",
      );
    });

    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(endpoints.gateway.testPlaygroundStream("gw-1"));
    expect(body.tools).toBeUndefined();
    expect(body.tool_choice).toBeUndefined();

    expect(
      screen.getByText(
        "Live streaming via Future AGI AI Gateway · Streamed answers are never cached",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Tools attached:/i)).not.toBeInTheDocument();

    const telemetry = screen.getByTestId("try-telemetry-bar");
    expect(telemetry).toHaveTextContent(/TTFT\s*\d+ ms/);
    expect(telemetry).toHaveTextContent("12 in / 6 out");
  });

  it("sends temperature to both compared models only while the slider is set", async () => {
    axios.post.mockResolvedValue({
      data: sseFrame("done", { status_code: 200 }),
    });
    render(
      <ModelTryIt
        row={MODEL_ROW}
        catalogRows={[
          { id: "anthropic/claude-sonnet-5-6", access: ACCESS.OWN_KEY },
        ]}
        gatewayId="gw-1"
        delegatedPlaygroundAvailable={true}
      />,
    );
    fireEvent.click(screen.getByTestId("compare-mode-toggle"));
    fireEvent.click(screen.getByTestId("toggle-controls-btn"));
    fireEvent.change(screen.getByTestId("try-prompt-input"), {
      target: { value: "Say hello" },
    });
    const sentTemperatures = async () => {
      axios.post.mockClear();
      fireEvent.click(await screen.findByTestId("try-run-btn"));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(2));
      return axios.post.mock.calls.map(([, body]) => body.temperature);
    };

    const slider = screen.getByRole("slider", { name: "Temperature" });
    expect(slider).toHaveAttribute("aria-valuetext", "Default");
    expect(await sentTemperatures()).toEqual([undefined, undefined]);

    fireEvent.change(slider, { target: { value: 0.3 } });
    expect(slider).toHaveAttribute("aria-valuetext", "0.30");
    expect(await sentTemperatures()).toEqual([0.3, 0.3]);

    fireEvent.click(screen.getByRole("button", { name: "Reset temperature" }));
    expect(slider).toHaveFocus();
    expect(await sentTemperatures()).toEqual([undefined, undefined]);
  });

  const runPrompt = () => {
    render(
      <ModelTryIt
        row={MODEL_ROW}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
      />,
    );
    fireEvent.change(screen.getByTestId("try-prompt-input"), {
      target: { value: "Say hello" },
    });
    fireEvent.click(screen.getByTestId("try-run-btn"));
  };
  // A stream that stays open until the test ends it.
  const openStream = () => {
    const stream = { text: "" };
    axios.post.mockImplementation(
      (_url, _body, config) =>
        new Promise((resolve, reject) => {
          stream.send = (piece) => {
            stream.text += piece;
            config.onDownloadProgress({
              event: { target: { responseText: stream.text } },
            });
          };
          stream.end = () => resolve({ data: stream.text });
          stream.fail = (error) => reject(error);
        }),
    );
    return stream;
  };

  it("says that the model is thinking, and shows its thinking above the answer", async () => {
    const stream = openStream();
    runPrompt();
    const pane = screen.getByTestId("try-pane-primary");
    expect(pane).toHaveTextContent("Waiting for the model… 0 s");
    await waitFor(() => expect(stream.send).toBeDefined());

    act(() => stream.send(sseFrame("delta", { reasoning: "Step 1. " })));
    act(() => stream.send(sseFrame("delta", { reasoning: "Step 2." })));
    expect(pane).toHaveTextContent("The model is thinking… 0 s");
    expect(screen.getByTestId("try-thinking")).toHaveTextContent(
      "Step 1. Step 2.",
    );
    // The first piece of thinking is the first token.
    expect(screen.getByTestId("try-telemetry-bar")).toHaveTextContent(
      /TTFT\s*\d+ ms/,
    );

    act(() => stream.send(sseFrame("delta", { content: "Hello" })));
    expect(pane).toHaveTextContent("Hello");
    expect(pane).not.toHaveTextContent("The model is thinking");
    await act(async () => stream.end());
    expect(screen.getByTestId("try-thinking")).toBeInTheDocument();
  });

  it.each([
    [
      "the gateway reports an error",
      (stream) => {
        stream.send(sseFrame("error", { message: "The model took too long." }));
        stream.end();
      },
    ],
    [
      "the connection breaks",
      (stream) => stream.fail(new Error("The model took too long.")),
    ],
  ])("keeps the text it has when %s", async (_name, breakStream) => {
    const stream = openStream();
    runPrompt();
    await waitFor(() => expect(stream.send).toBeDefined());
    act(() => stream.send(sseFrame("delta", { content: "Half an answer" })));
    await act(async () => breakStream(stream));
    const pane = screen.getByTestId("try-pane-primary");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The model took too long.",
    );
    expect(pane).toHaveTextContent("Half an answer");
    expect(pane).not.toHaveTextContent("Waiting for the model");
    // The text scrolls below the reason, so a long answer does not hide it.
    const scrolled =
      screen.getByText("Half an answer").parentElement.parentElement;
    expect(scrolled.previousElementSibling).toBe(screen.getByRole("alert"));
  });

  it("hands the chosen values to the API tab where its code reads them", () => {
    const onUseRequest = vi.fn();
    render(
      <ModelTryIt
        row={MODEL_ROW}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={true}
        onUseRequest={onUseRequest}
      />,
    );
    fireEvent.click(screen.getByTestId("toggle-controls-btn"));
    fireEvent.change(screen.getByRole("slider", { name: "Temperature" }), {
      target: { value: 0.3 },
    });
    fireEvent.click(screen.getByTestId("view-api-request-btn"));
    fireEvent.click(screen.getByRole("button", { name: "Open in API tab" }));
    const [request] = onUseRequest.mock.calls[0];
    expect(buildChatRequestSnapshot(request)).toMatchObject({
      model: MODEL_ROW.id,
      temperature: 0.3,
      max_tokens: 1024,
      stream: true,
    });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("keeps testsUnavailable gate disabled when delegatedPlaygroundAvailable is false", () => {
    render(
      <ModelTryIt
        row={MODEL_ROW}
        gatewayId="gw-1"
        baseUrl="https://gateway.example.test/v1"
        delegatedPlaygroundAvailable={false}
      />,
    );

    expect(
      screen.getByText(/Delegated playground testing is unavailable/i),
    ).toBeInTheDocument();
    expect(screen.getByTestId("try-run-btn")).toBeDisabled();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("passes strict response contract validation (VITE_API_CONTRACT_STRICT_RESPONSES=true) on text/event-stream SSE responses", async () => {
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");

    const sseBody =
      sseFrame("meta", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
      }) +
      sseFrame("delta", {
        tool_calls: [
          {
            index: 0,
            id: "call_strict_1",
            type: "function",
            function: {
              name: "get_weather",
              arguments: '{"location":"Tokyo"}',
            },
          },
        ],
      }) +
      sseFrame("done", {
        status_code: 200,
        guardrail_headers: {},
        blocked: false,
        warned: false,
        model: "openai/gpt-4o-mini",
        finish_reason: "tool_calls",
      });

    const realAxiosModule = await vi.importActual("src/utils/axios");
    const realAxios = realAxiosModule.default;
    const { checkResponseContract } = await vi.importActual(
      "src/api/contracts/openapi-contract-lazy",
    );

    const requestUrl =
      realAxiosModule.endpoints.gateway.testPlaygroundStream("gw-1");
    const fulfilledResponse = {
      status: 200,
      statusText: "OK",
      headers: { "content-type": "text/event-stream" },
      config: { url: requestUrl, method: "post" },
      data: sseBody,
    };

    // Real strict response contract validation accepts text/event-stream string body
    await expect(checkResponseContract(fulfilledResponse)).resolves.toBe(
      fulfilledResponse,
    );

    // Real axios response interceptor + streamGatewayTest succeeds under strict responses
    const originalAdapter = realAxios.defaults.adapter;
    realAxios.defaults.adapter = async (config) => ({
      status: 200,
      statusText: "OK",
      headers: { "content-type": "text/event-stream" },
      config,
      data: sseBody,
    });
    try {
      const response = await realAxios.post(requestUrl, {
        prompt: "Weather in Tokyo?",
        model: "openai/gpt-4o-mini",
      });
      expect(response.data).toBe(sseBody);
    } finally {
      realAxios.defaults.adapter = originalAdapter;
    }
  });
});
