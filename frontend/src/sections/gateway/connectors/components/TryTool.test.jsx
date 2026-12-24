import React from "react";
import { toolAnswer } from "../tool-form";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { typography } from "src/theme/typography";
import { Route, Routes, useLocation } from "react-router-dom";

import { renderMcp } from "../../mcp/testing/renderMcp";
import PlaygroundTab from "../../mcp/playground/PlaygroundTab";
import TryTool from "./TryTool";
import { runnerHref } from "../links";

const { testMutate, query, refetch, release, accountGet } = vi.hoisted(() => ({
  testMutate: vi.fn(),
  query: {},
  refetch: vi.fn(),
  release: { virtualServers: true, hidden: false },
  accountGet: vi.fn(),
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { enabled: true } }),
  useMCPTools: () => query,
  useTestMCPTool: () => ({ mutate: testMutate, isPending: false }),
}));
vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => release,
}));
vi.mock("../../shell/page-status", () => ({
  isMcpTabHidden: () => release.hidden,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: accountGet } };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "viewer-a" } }),
}));
vi.mock("../hooks/useConnectorCatalog", () => ({
  useConnectorCatalog: () => ({
    data: { apps: [{ ...APP, servers: [SERVER] }] },
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The MCP tools page's runner, reached by "Open in MCP tools", runs for an
// Admin.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8, currentOrganizationId: "org-a" }),
}));

const APP = { id: "e2e-echo", name: "E2E Echo" };
const SERVER = { server_id: "e2e-echo" };
const ECHO = {
  name: "e2e-echo__echo",
  server_id: "e2e-echo",
  description: "Echoes the text back.",
  input_schema: {
    type: "object",
    required: ["text"],
    properties: {
      text: { type: "string", description: "What to echo." },
      times: { type: "integer" },
      loud: { type: "boolean" },
      mode: { type: "string", enum: ["plain", "fancy"] },
    },
  },
};
const OTHER = { name: "crm__find", server_id: "crm" };

function show(props = {}) {
  return renderMcp(
    <TryTool gatewayId="gw-1" app={APP} server={SERVER} canManage {...props} />,
  );
}

// The drawer with the MCP tools page's runner behind its link.
function showWithRunner(returnFilters) {
  return renderMcp(
    <Routes>
      <Route
        path="/"
        element={
          <TryTool
            gatewayId="gw-1"
            app={APP}
            server={SERVER}
            canManage
            returnFilters={returnFilters}
          />
        }
      />
      <Route
        path="/dashboard/gateway/mcp"
        element={
          <>
            <HistoryState />
            <PlaygroundTab gatewayId="gw-1" />
          </>
        }
      />
    </Routes>,
  );
}

// Every location state the runner's history entry held, in order.
const historyStates = [];
function HistoryState() {
  historyStates.push(useLocation().state);
  return null;
}

function Destination() {
  const { pathname, search } = useLocation();
  return <output aria-label="Destination">{pathname + search}</output>;
}

async function open() {
  await userEvent.click(screen.getByRole("button", { name: "Try a tool" }));
}

beforeEach(() => {
  historyStates.length = 0;
  testMutate.mockReset();
  refetch.mockReset();
  accountGet.mockReset();
  release.virtualServers = true;
  release.hidden = false;
  Object.assign(query, {
    data: [ECHO, OTHER],
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch,
  });
});

describe("Try a tool in an app's drawer", () => {
  it("loads nothing until it is opened", () => {
    show();
    expect(screen.getByRole("heading", { name: "Try a tool" })).toBeTruthy();
    expect(screen.queryByLabelText(/text/i)).toBeNull();
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("shows the tool by its short name with a form from its schema", async () => {
    show();
    await open();
    expect(screen.getByText("echo")).toBeTruthy();
    const heading = screen.getByRole("heading", {
      name: "Try a tool",
      level: 3,
    });
    expect(heading).toHaveStyle({ fontSize: typography.m1.fontSize });
    expect(
      screen.getByText(
        "Run one of E2E Echo's tools once to check the connection works. This runs as an organization admin, not as one of your keys.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("No Rows To Show")).toBeNull();
    expect(screen.queryByText("e2e-echo__echo")).toBeNull();
    expect(screen.getByText("Echoes the text back.")).toBeTruthy();
    expect(screen.getByLabelText(/^text/i)).toBeTruthy();
    expect(screen.getByText("What to echo.")).toBeTruthy();
    expect(screen.getByLabelText("times")).toBeTruthy();
    expect(screen.getByRole("checkbox", { name: "loud" })).toBeTruthy();
    expect(screen.getByLabelText("mode")).toBeTruthy();
    // Only this app's tools.
    expect(screen.queryByText("find")).toBeNull();
  });

  it("starts on a tool that runs without approval, not the first one listed", async () => {
    query.data = [
      {
        name: "e2e-echo__delete_file",
        server_id: "e2e-echo",
        input_schema: { properties: { path: { type: "string" } } },
      },
      ECHO,
    ];
    show({
      server: {
        server_id: "e2e-echo",
        tools: [
          { name: "delete_file", access: "approval_required" },
          { name: "echo", access: "allowed" },
        ],
      },
    });
    await open();
    expect(screen.getByLabelText(/^text/i)).toBeTruthy();
    expect(screen.queryByLabelText(/^path/i)).toBeNull();
  });

  it("keeps the focused draft through a poll but withholds Run after inventory failure", async () => {
    const runner = (
      <TryTool gatewayId="gw-1" app={APP} server={SERVER} canManage />
    );
    const { rerender } = renderMcp(runner);
    await open();
    const input = screen.getByLabelText(/^text/i);
    await userEvent.type(input, "keep the draft");

    Object.assign(query, { isFetching: true });
    rerender(React.cloneElement(runner));
    expect(input).toHaveFocus();
    expect(input).toHaveValue("keep the draft");
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();

    Object.assign(query, { isFetching: false, isError: true });
    rerender(React.cloneElement(runner));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The gateway's tool list couldn't be loaded.",
    );
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);

    Object.assign(query, { isFetching: true });
    rerender(React.cloneElement(runner));
    expect(screen.getByRole("status")).toHaveTextContent("Loading");
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();

    Object.assign(query, { isFetching: false, isError: false });
    rerender(React.cloneElement(runner));
    expect(screen.getByLabelText(/^text/i)).toHaveValue("keep the draft");
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("keeps Run disabled until the required fields are filled, saying why", async () => {
    show();
    await open();
    const run = screen.getByRole("button", { name: "Run" });
    expect(run).toBeDisabled();
    expect(run).toHaveAccessibleDescription("Fill in text to run.");
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    expect(run).toBeEnabled();
    expect(screen.queryByText("Fill in text to run.")).toBeNull();
    await userEvent.type(screen.getByLabelText("times"), "2");
    await userEvent.click(screen.getByRole("checkbox", { name: "loud" }));
    act(() => run.focus());
    await userEvent.keyboard("{Enter}");
    expect(testMutate).toHaveBeenCalledTimes(1);
    expect(testMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw-1",
      name: "e2e-echo__echo",
      arguments: { text: "hello", times: 2, loud: true },
    });
  });

  it("puts a value of the wrong kind on its field and does not run", async () => {
    show();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.type(screen.getByLabelText("times"), "1.5");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(testMutate).not.toHaveBeenCalled();
    expect(screen.getByLabelText("times")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(screen.getByText("Enter a whole number.")).toBeTruthy();
  });

  it("shows the formatted result, with the raw answer behind a toggle", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        is_error: false,
        content: [{ type: "text", text: 'echo ok: {"text":"hello"}' }],
        duration_ms: 12,
        guardrail_pre: { decision: "internal" },
        server_id: "never-display-id",
      }),
    );
    show();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    expect(within(result).getByText("Ran")).toBeTruthy();
    expect(
      within(result).getByLabelText("Formatted result").textContent,
    ).toContain('echo ok: {"text":"hello"}');
    expect(within(result).queryByLabelText("Raw result")).toBeNull();
    await userEvent.click(
      within(result).getByRole("button", { name: "Show raw result" }),
    );
    expect(within(result).getByText("12ms")).toBeVisible();
    const raw = within(result).getByLabelText("Raw result");
    expect(raw.textContent).not.toMatch(/guardrail_pre|server_id|duration_ms/);
    expect(JSON.parse(raw.textContent)).toEqual([
      { type: "text", text: 'echo ok: {"text":"hello"}' },
    ]);
    expect(
      within(result).getByRole("button", { name: "Hide raw result" }),
    ).toHaveAttribute("aria-expanded", "true");
    await userEvent.keyboard("{Enter}");
    expect(within(result).queryByLabelText("Raw result")).toBeNull();
  });

  it.each([
    [
      "timeout",
      { error: { transportCode: "ECONNABORTED", message: "transport detail" } },
    ],
    [
      "generic gateway failure",
      {
        response: {
          error: { code: "gateway_error", message: "vendor detail" },
        },
      },
    ],
    [
      "an outcome the API could not confirm",
      {
        response: {
          is_error: true,
          code: "mcp_run_unconfirmed",
          error: "The tool may still have run. Check before you try again.",
        },
      },
    ],
    [
      "a proxy's timeout",
      { error: { statusCode: 504, message: "transport detail" } },
    ],
    ["no answer", {}],
    ["empty object", { response: {} }],
    ["missing content", { response: { is_error: false } }],
    [
      "missing outcome",
      { response: { content: [{ type: "text", text: "not trusted" }] } },
    ],
    [
      "nonboolean outcome",
      {
        response: {
          is_error: "false",
          content: [{ type: "text", text: "not trusted" }],
        },
      },
    ],
    [
      "contradictory error",
      {
        response: {
          is_error: false,
          error: { code: "gateway_error" },
          content: [],
        },
      },
    ],
    [
      "invalid content entry",
      { response: { is_error: false, content: [null] } },
    ],
    [
      "invalid text",
      { response: { is_error: false, content: [{ type: "text", text: 42 }] } },
    ],
    [
      "invalid data",
      { response: { is_error: false, content: [{ type: "image", data: [] }] } },
    ],
    [
      "invalid mime type",
      {
        response: {
          is_error: false,
          content: [{ type: "image", mimeType: null }],
        },
      },
    ],
  ])(
    "reports %s as an unconfirmed run and focuses the draft on review",
    async (_, outcome) => {
      const user = userEvent.setup();
      testMutate.mockImplementation((_, callbacks) =>
        outcome.error
          ? callbacks.onError(outcome.error)
          : callbacks.onSuccess(outcome.response),
      );
      show();
      await open();
      const field = screen.getByLabelText(/^text/i);
      await user.type(field, "x");
      await user.click(screen.getByRole("button", { name: "Run" }));
      const result = await screen.findByRole("status", { name: "Result" });
      expect(result).toHaveTextContent("Run not confirmed");
      expect(result).toHaveTextContent(
        "The tool may still have run. Check before you try again.",
      );
      expect(result).not.toHaveTextContent(
        /returned nothing|reported a problem|not trusted|vendor detail|transport detail|nothing changed/,
      );
      expect(within(result).queryByText("Ran")).toBeNull();
      expect(within(result).queryByText("Did not run")).toBeNull();
      expect(
        within(result).queryByRole("button", { name: "Show raw result" }),
      ).toBeNull();
      await user.click(
        screen.getByRole("button", { name: "Review arguments" }),
      );
      expect(field).toHaveFocus();
      expect(field).toHaveValue("x");
      expect(testMutate).toHaveBeenCalledTimes(1);
    },
  );

  it("shows an explicit empty answer only after a confirmed run", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({ is_error: false, content: [] }),
    );
    show();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "x");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    expect(result).toHaveTextContent("Ran");
    expect(result).toHaveTextContent("The tool ran and returned nothing.");
    expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
  });

  it("edits the arguments as JSON and back", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({ is_error: false, content: [] }),
    );
    show();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hi");
    await userEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
    const box = screen.getByLabelText("Arguments (JSON)");
    expect(JSON.parse(box.value)).toEqual({ text: "hi" });
    fireEvent.change(box, { target: { value: '{"text":"hi","times":3}' } });
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(testMutate.mock.calls[0][0].arguments).toEqual({
      text: "hi",
      times: 3,
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Edit as a form" }),
    );
    expect(screen.getByLabelText("times")).toHaveValue("3");
  });

  it("starts an unsupported nested schema in JSON in the drawer and MCP Tools", async () => {
    query.data = [
      {
        ...ECHO,
        input_schema: {
          properties: {
            filter: { type: "object" },
            rows: { type: "array", items: { type: "object" } },
          },
        },
      },
    ];
    showWithRunner();
    await open();
    expect(screen.getByLabelText("Arguments (JSON)")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit as JSON" })).toBeNull();
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(
      await screen.findByRole("link", { name: /Back to E2E Echo/i }),
    ).toBeVisible();
    expect(screen.getByLabelText("Arguments (JSON)")).toBeVisible();
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("keeps an unrepresentable JSON draft intact until explicit valid Run", async () => {
    show();
    await open();
    const toggle = screen.getByRole("button", { name: "Edit as JSON" });
    act(() => toggle.focus());
    await userEvent.keyboard("{Enter}");
    const editor = screen.getByLabelText("Arguments (JSON)");
    fireEvent.change(editor, { target: { value: '{"text":' } });
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByText("Fix the JSON and try again.")).toBeVisible();
    expect(editor).toHaveFocus();
    expect(testMutate).not.toHaveBeenCalled();
    const nested = { text: "hello", filter: { rows: [{ x: 1 }] } };
    const draft = JSON.stringify(nested, null, 2);
    fireEvent.change(editor, { target: { value: draft } });
    await userEvent.click(
      screen.getByRole("button", { name: "Edit as a form" }),
    );
    expect(
      screen.getByText(
        "These arguments can't be shown as a form. Keep editing them as JSON.",
      ),
    ).toBeVisible();
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(draft);
    expect(testMutate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(testMutate.mock.calls.map(([request]) => request.arguments)).toEqual(
      [nested],
    );
  });

  it("links to the MCP tools page's runner and back to the drawer", () => {
    expect(runnerHref(APP, "e2e-echo__echo")).toBe(
      "/dashboard/gateway/mcp?tab=playground&tool=e2e-echo__echo&from=e2e-echo",
    );
  });

  it("opens the MCP tools runner on the same tool with the typed value", async () => {
    showWithRunner({ search: "Echo", category: "developer", auth: "none" });
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(await screen.findByRole("combobox", { name: "Tool" })).toHaveValue(
      "echo",
    );
    expect(screen.getByLabelText(/^text/i)).toHaveValue("hello");
    expect(screen.queryByLabelText("Arguments (JSON)")).toBeNull();
    expect(
      screen.getByRole("link", { name: "Back to E2E Echo" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/connectors?app=e2e-echo&q=Echo&category=developer&auth=none",
    );
  });

  it("carries arguments edited as JSON to the MCP tools runner", async () => {
    showWithRunner();
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
    fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
      target: { value: '{"text":"from json","times":3}' },
    });
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(await screen.findByLabelText(/^text/i)).toHaveValue("from json");
    expect(screen.getByLabelText("times")).toHaveValue("3");
    await userEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
    expect(JSON.parse(screen.getByLabelText("Arguments (JSON)").value)).toEqual(
      { text: "from json", times: 3 },
    );
  });

  it("keeps the typed value out of the runner's address", async () => {
    showWithRunner();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    expect(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    ).toHaveAttribute("href", runnerHref(APP, "e2e-echo__echo"));
  });

  it("hands off a draft and clean answer without persisting either", async () => {
    const draft = "draft-history-marker";
    const answer = "answer-history-marker";
    const sensitive = "sk-test-synthetic-0001";
    const internal = "envelope-marker";
    const storage = vi.spyOn(Storage.prototype, "setItem");
    try {
      testMutate.mockImplementation((_, { onSuccess }) =>
        onSuccess({
          is_error: false,
          content: [{ type: "text", text: answer }],
          server_id: internal,
        }),
      );
      showWithRunner();
      await open();
      await userEvent.click(
        screen.getByRole("button", { name: "Edit as JSON" }),
      );
      fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
        target: { value: JSON.stringify({ text: draft, api_key: sensitive }) },
      });
      await userEvent.click(screen.getByRole("button", { name: "Run" }));
      expect(await screen.findByText("Ran")).toBeVisible();
      const link = screen.getByRole("link", { name: "Open in MCP tools" });
      const href = link.getAttribute("href");
      await userEvent.click(link);
      expect(
        JSON.parse((await screen.findByLabelText("Arguments (JSON)")).value),
      ).toEqual({ text: draft, api_key: "" });
      expect(await screen.findByLabelText("Result part 1")).toHaveTextContent(
        answer,
      );
      expect(screen.queryByText(`Ran on server ${internal}`)).toBeNull();
      expect(
        screen.getByLabelText("Submitted arguments"),
      ).not.toHaveTextContent(sensitive);
      await waitFor(() => expect(historyStates.at(-1)).toBeNull());
      expect(historyStates).toContainEqual(expect.any(Object));
      const persisted = JSON.stringify([
        href,
        historyStates,
        storage.mock.calls,
      ]);
      for (const value of [draft, answer, sensitive]) {
        expect(persisted).not.toContain(value);
      }
      expect(
        screen.getByRole("link", { name: "Back to E2E Echo" }),
      ).toBeInTheDocument();
      expect(testMutate).toHaveBeenCalledTimes(1);
    } finally {
      storage.mockRestore();
    }
  });

  it("keeps the typed value and the run out of the runner's history entry", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({ content: [{ type: "text", text: "echo ok hello" }] }),
    );
    showWithRunner();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("status", { name: "Result" });
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(await screen.findByLabelText(/^text/i)).toHaveValue("hello");
    await waitFor(() => expect(historyStates.at(-1)).toBeNull());
    expect(historyStates.length).toBeGreaterThan(0);
    for (const state of historyStates) {
      expect(JSON.stringify(state ?? null)).not.toContain("hello");
    }
  });

  it("asks for a secret-looking argument again in the MCP tools runner", async () => {
    showWithRunner();
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
    fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
      target: { value: '{"text":"hi","api_key":"abc","note":"sk-123"}' },
    });
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(
      JSON.parse((await screen.findByLabelText("Arguments (JSON)")).value),
    ).toEqual({ text: "hi", api_key: "", note: "" });
  });

  it("carries the last run's result to the MCP tools runner", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        is_error: false,
        content: [{ type: "text", text: 'echo ok: {"text":"hello"}' }],
        duration_ms: 12,
      }),
    );
    showWithRunner();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("status", { name: "Result" });
    await userEvent.click(
      screen.getByRole("link", { name: "Open in MCP tools" }),
    );
    expect(await screen.findByText("Submitted tool: echo")).toBeInTheDocument();
    expect(screen.getByLabelText("Submitted arguments").textContent).toContain(
      '"text": "hello"',
    );
    expect(screen.getByText("Success")).toBeInTheDocument();
    expect(testMutate).toHaveBeenCalledTimes(1);
  });

  it("withholds the whole runner from a reader", () => {
    show({ canManage: false });
    expect(screen.queryByRole("heading", { name: "Try a tool" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Try a tool" })).toBeNull();
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("refreshes an empty matching inventory without running a tool", async () => {
    query.data = [OTHER];
    show();
    await open();
    expect(
      screen.getByText("The gateway hasn't listed any tools for E2E Echo."),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(refetch).toHaveBeenCalledTimes(1));
  });
});

describe("Try a tool's safety", () => {
  const DELETE = {
    name: "e2e-echo__delete_file",
    server_id: "e2e-echo",
    input_schema: {
      type: "object",
      required: ["path"],
      properties: { path: { type: "string" } },
    },
  };
  const WEATHER = {
    name: "e2e-echo__get_weather",
    server_id: "e2e-echo",
    annotations: { readOnlyHint: true },
    input_schema: { properties: { city: { type: "string" } } },
  };
  const PURGE = {
    name: "e2e-echo__purge",
    server_id: "e2e-echo",
    input_schema: { properties: { all: { type: "boolean" } } },
  };
  const FIXTURE_APP = {
    ...APP,
    servers: [{ server_id: "e2e-echo", provider: "mcp" }],
    providers: [
      {
        id: "mcp",
        tools: [
          { name: "delete_file", destructive: true, read_only: false },
          { name: "echo", destructive: false, read_only: true },
        ],
      },
    ],
  };
  const FIXTURE_SERVER = {
    server_id: "e2e-echo",
    virtual_server: { slug: "e2e-echo" },
    tools: [
      { name: "delete_file", access: "approval_required" },
      { name: "echo", access: "allowed" },
      { name: "get_weather", access: "allowed" },
      { name: "purge", access: "denied" },
    ],
  };
  const showFixture = () => show({ app: FIXTURE_APP, server: FIXTURE_SERVER });

  async function pick(name) {
    await userEvent.click(screen.getByRole("combobox", { name: /Tool/ }));
    await userEvent.click(
      screen.getByRole("option", { name: new RegExp(`^${name}\\b`) }),
    );
  }

  beforeEach(() => {
    query.data = [DELETE, ECHO, WEATHER, PURGE];
  });

  it("shows each tool's access in the picker", async () => {
    showFixture();
    await open();
    await userEvent.click(screen.getByRole("combobox", { name: /Tool/ }));
    const listbox = screen.getByRole("listbox");
    const option = (name) =>
      within(listbox).getByRole("option", {
        name: new RegExp(`^${name}\\b`),
      });
    expect(option("delete_file")).toHaveTextContent("Needs approval");
    expect(option("echo")).toHaveTextContent("Read");
    expect(option("get_weather")).toHaveTextContent("Read");
    expect(option("purge")).toHaveTextContent("Blocked");
  });

  it("keeps the picker anchored to the field and wraps long names beside their badges", async () => {
    const longName = "very_long_tool_name_with_no_spaces_that_needs_to_wrap";
    query.data = [{ ...DELETE, title: longName }, ECHO];
    showFixture();
    await open();
    await userEvent.click(screen.getByRole("combobox", { name: /Tool/ }));
    const option = screen.getByRole("option", {
      name: new RegExp(`^${longName} Needs approval`),
    });
    const paper = option.closest(".MuiMenu-paper");
    const label = within(option).getByText(longName);
    const badgeWrapper = label.nextElementSibling;
    // The Select supplies its own field-sized min width. Long content should
    // never expand the menu beyond that width or crowd out the badge.
    expect(paper).toHaveStyle({
      maxWidth: "calc(100% - 32px)",
      overflowX: "hidden",
    });
    expect(label).toHaveStyle({
      whiteSpace: "normal",
      overflowWrap: "anywhere",
    });
    expect(badgeWrapper).toHaveStyle({ flexWrap: "wrap" });
    expect(within(badgeWrapper).getByText("Needs approval")).toBeVisible();
  });

  it("reviews a destructive allowed tool and sends exactly one request only on confirm", async () => {
    show({
      app: FIXTURE_APP,
      server: {
        ...FIXTURE_SERVER,
        tools: [
          { name: "delete_file", access: "allowed" },
          { name: "echo", access: "allowed" },
        ],
      },
    });
    await open();
    await pick("delete_file");
    expect(
      screen.getByText("delete_file can delete or overwrite data in E2E Echo."),
    ).toBeTruthy();
    await userEvent.type(screen.getByLabelText(/^path/i), "/tmp/synthetic.txt");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Run delete_file?",
    });
    expect(testMutate).not.toHaveBeenCalled();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(testMutate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Run" })).toHaveFocus();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await userEvent.click(
      within(
        await screen.findByRole("dialog", { name: "Run delete_file?" }),
      ).getByRole("button", { name: "Run delete_file" }),
    );
    expect(testMutate).toHaveBeenCalledTimes(1);
    expect(testMutate.mock.calls[0][0]).toEqual({
      gatewayId: "gw-1",
      name: "e2e-echo__delete_file",
      arguments: { path: "/tmp/synthetic.txt" },
    });
  });

  it("runs a read tool at once, with no warning", async () => {
    showFixture();
    await open();
    await pick("get_weather");
    expect(screen.queryByText(/You are asked to confirm/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(testMutate).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["purge", "The gateway blocks purge, so it can't run here."],
    [
      "delete_file",
      "An agent's call needs approval. You can't run this tool in this test.",
    ],
  ])("withholds Run and review for policy-gated %s", async (name, reason) => {
    showFixture();
    await open();
    await pick(name);
    expect(screen.queryByRole("button", { name: /^Run/ })).toBeNull();
    expect(screen.getByText(reason)).toBeVisible();
    const choose = screen.getByRole("button", { name: "Choose another tool" });
    await userEvent.click(choose);
    expect(screen.getByRole("combobox", { name: /Tool/ })).toHaveFocus();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(testMutate).not.toHaveBeenCalled();
  });

  // The API's refusals, as its client hands them over: an error with a code.
  it.each([
    [
      "mcp_access_default_deny",
      403,
      "The organization's access rules don't allow this test to run.",
    ],
    ["mcp_access_denied", 403, "An access rule refused this tool."],
    [
      "mcp_approval_required",
      403,
      "An agent's call needs approval. You can't run this tool in this test.",
    ],
    [
      "mcp_tool_not_found",
      404,
      "The gateway no longer lists get_weather. Choose another tool.",
    ],
    ["mcp_tool_ambiguous", 409, "Two tools have this name."],
  ])(
    "words the refusal %s and withholds Run",
    async (code, statusCode, text) => {
      const message = {
        mcp_access_denied: "An access rule refused this tool.",
        mcp_tool_ambiguous: "Two tools have this name.",
      }[code];
      testMutate.mockImplementation((_, { onError }) =>
        onError({ code, statusCode, message: message ?? "internal detail" }),
      );
      showFixture();
      await open();
      await pick("get_weather");
      await userEvent.click(screen.getByRole("button", { name: "Run" }));
      const result = await screen.findByRole("status", { name: "Result" });
      expect(result).toHaveTextContent("Did not run");
      expect(result).toHaveTextContent(text);
      expect(result).not.toHaveTextContent("internal detail");
      expect(screen.queryByRole("button", { name: /^Run/ })).toBeNull();
    },
  );

  it("offers Run again after a call that did not run but may later", async () => {
    testMutate.mockImplementation((_, { onError }) =>
      onError({
        code: "gateway_unreachable",
        statusCode: 503,
        message: "The gateway is away, so the tool did not run.",
      }),
    );
    showFixture();
    await open();
    await pick("get_weather");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    expect(result).toHaveTextContent("Did not run");
    expect(result).toHaveTextContent(
      "The gateway is away, so the tool did not run.",
    );
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });

  it("shows a tool's own error as its answer, not as a refusal", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        is_error: true,
        content: [{ type: "text", text: "No such city" }],
      }),
    );
    showFixture();
    await open();
    await pick("get_weather");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    expect(result).toHaveTextContent("Ran and returned an error");
    expect(result).toHaveTextContent("No such city");
    expect(result).not.toHaveTextContent(/Did not run|not confirmed/);
    expect(screen.getByRole("button", { name: "Run again" })).toBeEnabled();
  });

  it("says that a tool ran when its result is withheld", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        is_error: true,
        code: "mcp_result_withheld",
        error: "The tool ran, but the gateway withheld its result.",
      }),
    );
    showFixture();
    await open();
    await pick("get_weather");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    expect(result).toHaveTextContent("Ran, no result");
    expect(result).toHaveTextContent(
      "The tool ran, but the gateway withheld its result.",
    );
  });

  it("sends one request for two clicks that land before a render", async () => {
    showFixture();
    await open();
    await pick("get_weather");
    const run = screen.getByRole("button", { name: "Run" });
    act(() => {
      run.click();
      run.click();
    });
    expect(testMutate).toHaveBeenCalledTimes(1);
  });

  it("does not offer a repeat Run after a newly typed approval refusal", async () => {
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        error: { code: "mcp_approval_required", message: "internal detail" },
      }),
    );
    showFixture();
    await open();
    await pick("get_weather");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByText("Did not run")).toBeVisible();
    expect(screen.getByRole("status", { name: "Result" })).toHaveTextContent(
      "An agent's call needs approval. You can't run this tool in this test.",
    );
    expect(screen.queryByRole("button", { name: /^Run/ })).toBeNull();
    expect(screen.queryByText("internal detail")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Choose another tool" }),
    ).toBeEnabled();
    expect(testMutate).toHaveBeenCalledTimes(1);
  });

  it.each(["retain", "leave"])(
    "locks one pending run when readers %s the panel",
    async (choice) => {
      const user = userEvent.setup();
      let settle;
      testMutate.mockImplementation((_, { onSuccess }) => {
        settle = () =>
          onSuccess({
            is_error: false,
            content: [{ type: "text", text: "settled answer" }],
          });
      });
      showFixture();
      await open();
      const text = screen.getByLabelText(/^text/i);
      await user.type(text, "original");
      const run = screen.getByRole("button", { name: "Run" });
      await user.dblClick(run);
      const busy = screen.getByRole("button", { name: "Running…" });
      expect(busy).toBeDisabled();
      expect(busy).toHaveAttribute("aria-busy", "true");
      expect(text).toBeDisabled();
      await user.type(text, "not captured");
      expect(text).toHaveValue("original");
      const picker = screen.getByRole("combobox", { name: /Tool/ });
      expect(picker).toHaveAttribute("aria-disabled", "true");
      await user.click(picker);
      expect(screen.queryByRole("option")).toBeNull();
      expect(
        screen.getByRole("button", { name: "Edit as JSON" }),
      ).toBeDisabled();
      fireEvent.click(busy);
      await user.keyboard("{Enter}");
      expect(
        testMutate.mock.calls.map(([request]) => request.arguments),
      ).toEqual([{ text: "original" }]);
      if (choice === "leave") {
        await user.click(
          screen.getByRole("button", { name: "Close tool runner" }),
        );
        expect(screen.queryByText(/cancell?ed/i)).toBeNull();
        expect(screen.queryByRole("button", { name: "Running…" })).toBeNull();
      }
      await act(settle);
      if (choice === "retain") {
        expect(await screen.findByText("settled answer")).toBeVisible();
        expect(screen.queryByRole("button", { name: "Running…" })).toBeNull();
        expect(screen.getAllByRole("status", { name: "Result" })).toHaveLength(
          1,
        );
      } else
        expect(screen.queryByRole("status", { name: "Result" })).toBeNull();
      expect(testMutate).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["available", "no matching server", "off", "hidden"])(
    "puts Next after a successful expanded result only with Virtual servers %s",
    async (condition) => {
      testMutate.mockImplementation((_, { onSuccess }) =>
        onSuccess({ is_error: false, content: [{ type: "text", text: "ok" }] }),
      );
      release.virtualServers = condition !== "off";
      release.hidden = condition === "hidden";
      const server = {
        ...FIXTURE_SERVER,
        virtual_server:
          condition === "no matching server"
            ? null
            : FIXTURE_SERVER.virtual_server,
      };
      renderMcp(
        <Routes>
          <Route
            path="/"
            element={
              <TryTool
                gatewayId="gw-1"
                app={FIXTURE_APP}
                server={server}
                canManage
              />
            }
          />
          <Route path="/dashboard/gateway/mcp" element={<Destination />} />
        </Routes>,
      );
      await open();
      await userEvent.type(screen.getByLabelText(/^text/i), "hello");
      await userEvent.click(screen.getByRole("button", { name: "Run" }));
      const result = await screen.findByRole("status", { name: "Result" });
      await userEvent.click(
        within(result).getByRole("button", { name: "Show raw result" }),
      );
      const next = screen.queryByRole("link", {
        name: "Virtual servers in MCP",
      });
      if (condition === "available") {
        expect(next).toHaveAttribute(
          "href",
          "/dashboard/gateway/mcp?tab=virtual",
        );
        const raw = within(result).getByLabelText("Raw result");
        expect(
          raw.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
        expect(result).not.toContainElement(next);
        expect(next.parentElement).toHaveTextContent(
          "Next: You can choose which of E2E Echo's tools agents can call and which need approval under Virtual servers in MCP.",
        );
        await userEvent.click(next);
        expect(
          await screen.findByRole("status", { name: "Destination" }),
        ).toHaveTextContent("/dashboard/gateway/mcp?tab=virtual");
      } else expect(next).toBeNull();
    },
  );

  it("copies the wrapped answer without changing the original payload", async () => {
    const content = [{ type: "text", text: "a".repeat(420) }];
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    testMutate.mockImplementation((_, { onSuccess }) =>
      onSuccess({
        is_error: false,
        content,
        guardrail_pre: "internal",
        server_id: "internal",
        duration_ms: 3,
      }),
    );
    showFixture();
    await open();
    await userEvent.type(screen.getByLabelText(/^text/i), "hello");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const result = await screen.findByRole("status", { name: "Result" });
    await userEvent.click(
      within(result).getByRole("button", { name: "Show raw result" }),
    );
    await userEvent.click(
      within(result).getByRole("button", { name: "Copy raw result" }),
    );
    expect(writeText).toHaveBeenCalledTimes(1);
    // The button is named by its text, so the copy is heard as "Copied".
    expect(
      await within(result).findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();
    const raw = within(result).getByLabelText("Raw result");
    expect(raw).toHaveStyle({
      whiteSpace: "pre-wrap",
      overflowWrap: "anywhere",
    });
    expect(writeText).toHaveBeenCalledWith(raw.textContent);
    expect(JSON.parse(raw.textContent)).toEqual(content);
  });
});

it.each(["picker", "account"])(
  "keeps policy badges and independent destructive hints in the %s",
  async (surface) => {
    const entries = [
      ["Denied", { access: "denied", read_only: true }, "Blocked", false],
      [
        "Approval",
        { access: "approval_required", read_only: true },
        "Needs approval",
        false,
      ],
      ["Allowed fixture", { access: "allowed" }, "Allowed", false],
      ["Unknown", {}, "Access not listed", false],
      ["Reads", { read_only: true }, "Read", false],
      ["Writes", { read_only: false, destructive: false }, "Write", false],
      [
        "Explicit change",
        { access: "denied", destructive: true, read_only: true },
        "Blocked",
        true,
      ],
      [
        "Derived change",
        { annotations: { readOnlyHint: false } },
        "Write",
        true,
      ],
    ];
    const data = entries.map(([title, facts], i) => ({
      ...facts,
      name: `e2e-echo__fixture_${i}`,
      title,
      server_id: SERVER.server_id,
    }));
    if (surface === "account") {
      accountGet.mockResolvedValue({ data: { result: { tools: data } } });
      show({
        server: { ...SERVER, credential_mode: "per_user" },
        canManage: false,
      });
      await userEvent.click(
        screen.getByRole("button", { name: "View your account's tools" }),
      );
      await screen.findByRole("list", { name: "Tools on your account" });
    } else {
      query.data = data;
      show();
      await open();
      await userEvent.click(screen.getByRole("combobox", { name: /Tool/ }));
    }
    const rows = screen.getAllByRole(
      surface === "account" ? "listitem" : "option",
    );
    expect(rows).toHaveLength(entries.length);
    entries.forEach(([title, , badge, destructive], i) => {
      expect(within(rows[i]).getByText(title)).toBeVisible();
      expect(within(rows[i]).getByText(badge, { exact: true })).toBeVisible();
      const warning = within(rows[i]).queryByText(
        "May delete or overwrite data",
      );
      if (destructive) expect(warning).toBeVisible();
      else expect(warning).toBeNull();
    });
    expect(testMutate).not.toHaveBeenCalled();
  },
);

it("distinguishes valid empty tool output from an unconfirmed answer", () => {
  expect(toolAnswer({ is_error: false, content: [] })).toEqual({
    text: "",
    raw: "[]",
  });
  for (const response of [
    {},
    { is_error: false },
    { is_error: false, content: [{}] },
  ]) {
    expect(toolAnswer(response)).toBeNull();
  }
});
