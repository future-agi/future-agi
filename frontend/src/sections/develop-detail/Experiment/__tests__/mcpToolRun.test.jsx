// An MCP server tool as a run source: connect, map, test one row, run. Answers
// have the server's shape (futureagi/model_hub/views/mcp_tool_test.py).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { newRunCard } from "../experimentFormValues";
import { experimentBodyOfValues } from "../experimentBody";
import { wireExperimentBody } from "../serverBody";
import { PROMPT_CONFIG_TYPE } from "../constants";
import McpToolRunForm from "../McpToolRunForm";

const LIST = "/model-hub/r4/mcp/list-tools/";
const CALL = "/model-hub/r4/mcp/call/";
const URL_ = "https://mcp.example.com/mcp";
const ORDER = "c0000000-0000-4000-8000-000000000001";
const COLUMNS = [{ id: ORDER, name: "order_id", data_type: "text" }];

const LISTED = {
  simulated: false,
  provenance: "upstream",
  server: {
    name: "mcp.example.com",
    known: true,
    url: URL_,
    transport: "http",
  },
  tools: [
    {
      name: "refund",
      description: "Refund an order",
      inputSchema: {
        type: "object",
        properties: {
          order_id: { type: "string" },
          amount: { type: "integer" },
        },
        required: ["order_id"],
      },
      annotations: { destructiveHint: true },
    },
  ],
  latency_ms: 12.4,
};
const called = (over = {}) => ({
  simulated: false,
  provenance: "upstream",
  host: "mcp.example.com",
  tool: "refund",
  status: 200,
  output: "refunded A-1",
  raw: {},
  error: null,
  latency_ms: 81.6,
  ...over,
});

const state = { form: null, answer: null };
function Harness() {
  const form = useForm({
    defaultValues: {
      userEvalMetrics: [],
      promptConfig: [newRunCard(PROMPT_CONFIG_TYPE.MCP_TOOL)],
    },
  });
  state.form = form;
  return (
    <ExperimentFormContext.Provider
      value={{
        datasetId: "ds-1",
        mappingColumns: COLUMNS,
        sampleRow: { row_id: "row-1" },
      }}
    >
      <McpToolRunForm
        control={form.control}
        setValue={form.setValue}
        fieldPrefix="promptConfig.0"
        letters={["A"]}
      />
    </ExperimentFormContext.Provider>
  );
}

const card = () => state.form.getValues("promptConfig.0");
const setTool = (patch) =>
  state.form.setValue("promptConfig.0.mcp_tool", {
    ...card().mcp_tool,
    ...patch,
  });
const wire = () =>
  wireExperimentBody(
    experimentBodyOfValues(
      { ...state.form.getValues(), experimentType: "llm" },
      { datasetId: "ds-1" },
    ),
    { columns: COLUMNS },
  );
const sent = (url) =>
  axios.post.mock.calls.filter(([to]) => to === url).map(([, body]) => body);

beforeEach(() => {
  state.answer = called();
  vi.spyOn(axios, "post").mockImplementation(async (url) => ({
    data: { status: true, result: url === LIST ? LISTED : state.answer },
  }));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

async function connect() {
  render(<Harness />);
  fireEvent.change(screen.getByTestId("mcp-command"), {
    target: { value: ` ${URL_} ` },
  });
  fireEvent.click(screen.getByTestId("mcp-connect"));
  await screen.findByTestId("mcp-args");
}

describe("an MCP server tool run", () => {
  it("connects by URL; a command is greyed with the reason", async () => {
    await connect();
    expect(sent(LIST)).toEqual([
      { transport: "http", url: URL_, name: "", headers: [] },
    ]);
    expect(screen.getByText("mcp.example.com · 1 tools")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "stdio command" }),
    ).toBeDisabled();
    expect(screen.getByTestId("mcp-stdio-reason")).toBeInTheDocument();
    // Its answer is the server's own: nothing calls it an example.
    expect(screen.queryByTestId("mcp-example-note")).toBeNull();
  });

  it("tests the row with typed arguments, for real, and says so", async () => {
    await connect();
    setTool({
      arguments: {
        order_id: { kind: "column", column: ORDER },
        amount: { kind: "constant", value: "5" },
      },
    });
    expect(await screen.findByTestId("mcp-side-effects")).toHaveTextContent(
      /every row of the run call it for real/,
    );
    fireEvent.click(screen.getByTestId("mcp-test"));
    const result = await screen.findByTestId("mcp-test-result");
    expect(sent(CALL)).toEqual([
      {
        server: expect.objectContaining({ transport: "http", url: URL_ }),
        tool: "refund",
        arguments: {
          order_id: { kind: "column", column: ORDER },
          amount: { kind: "constant", value: 5 },
        },
        side_effects: "real",
        dataset_id: "ds-1",
        row_id: "row-1",
      },
    ]);
    expect(result).toHaveTextContent("refund(order_id, amount) · 82 ms");
    expect(result).toHaveTextContent("refunded A-1");
    expect(screen.queryByTestId("mcp-test-simulated")).toBeNull();
  });

  it("shows the tool's error as an error", async () => {
    state.answer = called({ output: null, error: "Order not found." });
    await connect();
    fireEvent.click(screen.getByTestId("mcp-test"));
    const result = await screen.findByTestId("mcp-test-result");
    expect(result).toHaveTextContent("82 ms · error");
    expect(result).toHaveTextContent("Order not found.");
  });

  it("shows why the server could not be reached", async () => {
    axios.post.mockRejectedValueOnce({
      status: false,
      result: "Couldn't resolve the MCP server host. Check the URL and retry.",
    });
    render(<Harness />);
    fireEvent.change(screen.getByTestId("mcp-command"), {
      target: { value: URL_ },
    });
    fireEvent.click(screen.getByTestId("mcp-connect"));
    expect(
      await screen.findByText(/Couldn't resolve the MCP server host/),
    ).toBeInTheDocument();
    expect(card().mcp_tool.tool).toBeNull();
  });

  it("creates the run with what the server reads, and nothing of the card", async () => {
    await connect();
    setTool({
      auth: { kind: "bearer", secret: "MCP_KEY" },
      arguments: {
        order_id: { kind: "column", column: ORDER },
        amount: { kind: "constant", value: "5" },
      },
    });
    await waitFor(() => expect(card().mcp_tool.auth.kind).toBe("bearer"));
    const { body, blocks } = wire();
    expect(blocks).toEqual([]);
    expect(body.prompt_config).toEqual([
      {
        name: expect.stringContaining("refund"),
        target_type: "mcp_tool",
        mcp_tool: {
          server: {
            transport: "http",
            url: expect.stringContaining(URL_),
            name: "mcp.example.com",
          },
          tool: "refund",
          arguments: {
            order_id: { kind: "column", column: ORDER },
            amount: { kind: "constant", value: 5 },
          },
          auth: { kind: "bearer", secret: "MCP_KEY" },
        },
      },
    ]);
  });

  it.each([
    ["before it is connected", {}, /Connect the MCP server's URL/],
    [
      "with a command",
      { server: { transport: "stdio", command: "npx mcp" }, tool: "refund" },
      /started by a command can't run here/,
    ],
    [
      "without a tool",
      { server: { transport: "http", url: URL_ } },
      /pick a tool/,
    ],
    [
      "without the secret its auth sends",
      {
        server: { transport: "http", url: URL_ },
        tool: "refund",
        auth: { kind: "bearer", secret: "" },
      },
      /secret/,
    ],
  ])("blocks Run %s, and says what to do", (_, patch, text) => {
    render(<Harness />);
    setTool(patch);
    expect(wire().blocks[0].text).toMatch(text);
  });
});
