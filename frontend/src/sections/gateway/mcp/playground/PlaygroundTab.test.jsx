import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Link, useLocation } from "react-router-dom";

import { renderMcp } from "../testing/renderMcp";
import PlaygroundTab from "./PlaygroundTab";
import { carriedRunLinkState, carryRun, newCarryId } from "./carriedRun";
import { ADMIN_LEVELS, expectEditable } from "../../testing/adminOnly";
import { rememberConnectorReturn } from "../../connectors/links";

const { catalog, testMutate, query, refetch, useTools } = vi.hoisted(() => ({
  catalog: { apps: [] },
  testMutate: vi.fn(),
  query: {},
  refetch: vi.fn(),
  useTools: vi.fn(),
}));
const TOOLS = [
  {
    name: "crm-tools__find_account",
    server_id: "crm-tools",
    upstream_name: "find_account",
  },
  {
    name: "support-tools__search_docs",
    server_id: "support-tools",
    upstream_name: "search_docs",
  },
];
vi.mock("../../connectors/hooks/useConnectorCatalog", () => ({
  useConnectorCatalog: () => ({ data: catalog }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { tool_call_explorer: true } } }),
  useMCPTools: (...args) => {
    useTools(...args);
    return query;
  },
  useTestMCPTool: (options) => {
    useTestTool(options);
    return { mutate: testMutate, isPending: open.run };
  },
}));
// Whether a run waits for its answer.
const { open, useTestTool } = vi.hoisted(() => ({
  open: { run: false },
  useTestTool: vi.fn(),
}));

// Running a tool is Owner or Admin only (useGatewayAdmin); these cases act
// as an Admin unless they set another level.
const { org } = vi.hoisted(() => ({ org: { id: "org-1", level: 8 } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: org.id,
    orgLevel: org.level,
  }),
}));

// A block body: a function returned from beforeEach runs as its teardown.
beforeEach(() => {
  open.run = false;
  testMutate.mockReset();
  refetch.mockReset();
  useTools.mockClear();
  Object.assign(query, {
    data: TOOLS,
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch,
  });
  org.id = "org-1";
  org.level = 8;
  catalog.apps = [
    {
      id: "crm-tools",
      name: "CRM Tools",
      servers: [{ server_id: "crm-tools", connected: true }],
    },
  ];
});

describe("PlaygroundTab recovery", () => {
  it("retries failed tools instead of showing an empty state and never executes on retry", () => {
    Object.assign(query, { data: undefined, isError: true });
    const view = renderMcp(<PlaygroundTab gatewayId="gw-1" />);
    expect(screen.queryByText("No tools to run")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledOnce();
    expect(testMutate).not.toHaveBeenCalled();
    Object.assign(query, { data: TOOLS, isError: false });
    view.rerender(<PlaygroundTab gatewayId="gw-1" />);
    expect(screen.getByRole("combobox", { name: "Tool" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("labels a retained list stale and keeps arguments while retrying", () => {
    const view = renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
      target: { value: '{"query":"keep me"}' },
    });
    query.isError = true;
    view.rerender(<PlaygroundTab gatewayId="gw-1" />);
    expect(screen.getByText(/Tool inventory is stale/)).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
      "crm-tools__find_account",
    );
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(
      '{"query":"keep me"}',
    );
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("does not mistake a stale empty list for a successful empty response", () => {
    Object.assign(query, { data: [], isError: true });
    renderMcp(<PlaygroundTab gatewayId="gw-1" />);
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(screen.queryByText("No tools to run")).toBeNull();
  });

  it("preserves the successful empty state", () => {
    query.data = [];
    renderMcp(<PlaygroundTab gatewayId="gw-1" />);
    expect(screen.getByText("No tools to run")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("keeps runtime-off distinct and issues no retry or tool call", () => {
    Object.assign(query, { data: undefined, isError: true });
    renderMcp(<PlaygroundTab gatewayId="gw-1" runtimeOff />);
    expect(
      screen.getByText(/Live MCP operations are unavailable/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.queryByText("No tools to run")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(testMutate).not.toHaveBeenCalled();
    expect(useTools).toHaveBeenLastCalledWith("gw-1", { enabled: false });
  });
});

describe("PlaygroundTab reached from an app's drawer", () => {
  it("returns to the visible catalog app with only public filters", () => {
    renderMcp(<HandoffView />, {
      route:
        "/?tool=crm-tools__find_account&from=crm-tools&fromName=FORGED&binding=forged-binding&signin=forged-outcome&arguments=forged-arguments&q=crm&category=Sales&auth=api-key&availability=available&view=connected",
    });
    const back = screen.getByRole("link", { name: "Back to CRM Tools" });
    const search =
      "?app=crm-tools&q=crm&category=Sales&auth=api-key&availability=available&view=connected";
    expect(back).toHaveAttribute(
      "href",
      `/dashboard/gateway/connectors${search}`,
    );
    fireEvent.click(back);
    expect(
      JSON.parse(screen.getByTestId("handoff-entry").textContent),
    ).toMatchObject({
      pathname: "/dashboard/gateway/connectors",
      search,
      state: null,
    });
  });

  it("ignores an untrusted return name and offers the Connectors list", () => {
    catalog.apps = [];
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account&from=crm-tools&fromName=CRM+Tools",
    });
    expect(
      screen.getByRole("link", { name: "Back to Connectors" }),
    ).toHaveAttribute("href", "/dashboard/gateway/connectors");
  });

  it("uses the filtered Connectors list when the app is not visible", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/?tool=crm-tools__find_account&from=unknown-app&fromName=Forged&q=crm",
    });
    expect(
      screen.getByRole("link", { name: "Back to Connectors" }),
    ).toHaveAttribute("href", "/dashboard/gateway/connectors?q=crm");
    expect(screen.queryByText(/Forged/)).toBeNull();
  });

  it("keeps the drawer name only while its remembered scope matches", () => {
    catalog.apps = [];
    const id = newCarryId();
    rememberConnectorReturn(id, "org-1", "gw-1", {
      id: "crm-tools",
      name: "CRM Tools",
    });
    const view = renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: {
        pathname: "/dashboard/gateway/mcp",
        search: "?from=crm-tools&fromName=Forged&q=crm",
        state: carriedRunLinkState(id),
      },
    });
    expect(
      screen.getByRole("link", { name: "Back to CRM Tools" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/connectors?app=crm-tools&q=crm",
    );
    org.id = "other-org";
    view.rerender(<PlaygroundTab gatewayId="gw-1" />);
    expect(
      screen.getByRole("link", { name: "Back to Connectors" }),
    ).toHaveAttribute("href", "/dashboard/gateway/connectors?q=crm");
  });

  it("shows no link back when it was opened on its own", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    expect(screen.queryByRole("link", { name: /^Back to/ })).toBeNull();
  });
});

describe("PlaygroundTab", () => {
  it.each(["success", "error"])(
    "attaches a late %s to its submitted tool and arguments",
    (outcome) => {
      renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
        route: "/?tool=crm-tools__find_account",
      });
      fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
        target: { value: '{"query":"submitted"}' },
      });
      fireEvent.click(screen.getByRole("button", { name: "Run" }));
      const callbacks = testMutate.mock.calls[0][1];
      fireEvent.change(screen.getByRole("combobox", { name: "Tool" }), {
        target: { value: "support-tools__search_docs" },
      });
      fireEvent.click(
        screen.getByRole("option", { name: "support-tools__search_docs" }),
      );
      fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
        target: { value: '{"query":"next request"}' },
      });
      act(() => {
        if (outcome === "success")
          callbacks.onSuccess({
            content: [{ type: "text", text: "Original answer" }],
          });
        else
          callbacks.onError({
            message: "Original failure",
            code: "mcp_run_refused",
            statusCode: 409,
          });
      });
      expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
        "support-tools__search_docs",
      );
      expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(
        '{"query":"next request"}',
      );
      expect(
        screen.getByText("Submitted tool: crm-tools__find_account"),
      ).toBeInTheDocument();
      expect(screen.getByText(/"query": "submitted"/)).toBeInTheDocument();
      expect(
        screen.getByText(
          outcome === "success" ? "Original answer" : "Original failure",
        ),
      ).toBeInTheDocument();
      expect(testMutate).toHaveBeenCalledOnce();
    },
  );

  it("sends no second run while one waits for its answer", () => {
    testMutate.mockImplementation(() => {
      open.run = true;
    });
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    const busy = screen.getByRole("button", { name: /^Run/ });
    expect(busy).toBeDisabled();
    fireEvent.click(busy);
    expect(testMutate).toHaveBeenCalledOnce();
  });

  it("sends one run for two clicks before the page shows that it is open", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    const button = screen.getByRole("button", { name: "Run" });
    act(() => {
      button.click();
      button.click();
    });
    expect(testMutate).toHaveBeenCalledOnce();
    act(() => testMutate.mock.calls[0][1].onSuccess({ content: [] }));
    fireEvent.click(button);
    expect(testMutate).toHaveBeenCalledTimes(2);
  });

  // The API answers a reported failure with an error object
  // ({message, code}); the result shows its text, never "[object Object]".
  it.each([
    [
      "an error object",
      { message: "Gateway request failed.", code: "gateway_error" },
      "Gateway request failed.",
    ],
    [
      "an error object with only a code",
      { code: "tool_denied" },
      "tool_denied",
    ],
    [
      "an error string",
      "tool not found: crm-tools__find_account",
      "tool not found: crm-tools__find_account",
    ],
  ])("shows %s in a run's answer as its text", (_, error, text) => {
    testMutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({ error, is_error: true }),
    );
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert")).toHaveTextContent(text);
    expect(screen.getByText("Error")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("[object Object]");
  });

  // A tool its virtual server holds for an approval did not run: the API
  // answers with its own sentence and code, and the run shows that sentence
  // once, never the code alone.
  it("says why a tool that needs an approval did not run", () => {
    const sentence =
      "This tool needs an approval before it runs, so Try a tool cannot run it. Agents' calls to it wait for an approval under MCP > Approvals.";
    testMutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({
        error: { message: sentence, code: "mcp_approval_required" },
      }),
    );
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert")).toHaveTextContent(sentence);
    expect(screen.getAllByText(sentence)).toHaveLength(1);
    expect(document.body.textContent).not.toContain("approval_required");
  });

  it("shows a failed request's error object as its text", () => {
    testMutate.mockImplementation((_vars, { onError }) =>
      onError({
        message: "That tool is not on this organization's servers.",
        code: "mcp_tool_not_found",
        statusCode: 404,
      }),
    );
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "That tool is not on this organization's servers.",
    );
    expect(document.body.textContent).not.toContain("[object Object]");
  });

  it.each([
    [
      "a lost connection",
      ({ onError }) =>
        onError({ message: "Network Error", transportCode: "ERR_NETWORK" }),
    ],
    [
      "an outcome the API could not confirm",
      ({ onSuccess }) =>
        onSuccess({
          is_error: true,
          code: "mcp_run_unconfirmed",
          error: "The tool may still have run. Check before you try again.",
        }),
    ],
  ])("says that the tool may still have run after %s", (_, answer) => {
    testMutate.mockImplementation((_vars, callbacks) => answer(callbacks));
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/?tool=crm-tools__find_account",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByText("Run not confirmed")).toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      "The tool may still have run. Check before you try again.",
    );
    expect(alert.className).toMatch(/warning/i);
    // The app's own toast for a failed request stays away.
    expect(useTestTool).toHaveBeenCalledWith({ meta: { errorHandled: true } });
    expect(screen.queryByText("Error")).toBeNull();
    expect(document.body.textContent).not.toContain("Network Error");
  });

  it.each([
    ["no link", "an older gateway", 400, "gateway_not_org_scoped", 0],
    ["no link", "a gateway that is away", 503, "gateway_unreachable", 0],
    ["no link", "an unknown tool", 404, "mcp_tool_not_found", 0],
    ["a link", "an access rule", 403, "mcp_access_denied", 1],
    ["a link", "a guardrail", 403, "mcp_call_blocked", 1],
    ["a link", "another gateway refusal", 409, "mcp_run_refused", 1],
  ])(
    "shows %s to Tool calls after a refusal by %s",
    (_link, _by, statusCode, code, links) => {
      testMutate.mockImplementation((_vars, { onError }) =>
        onError({ statusCode, code, message: "The tool did not run." }),
      );
      renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
        route: "/?tool=crm-tools__find_account",
      });
      fireEvent.click(screen.getByRole("button", { name: "Run" }));
      expect(screen.getByText("The tool did not run.")).toBeInTheDocument();
      expect(
        screen.queryAllByRole("link", { name: "View in Tool calls" }),
      ).toHaveLength(links);
    },
  );

  it("does not promise arguments from a schema the tools API does not send", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />);
    expect(document.body.textContent).not.toMatch(/pre-filled|input schema/i);
    expect(
      screen.getByText(
        /Running a tool requires MCP to be on and an organization Owner or Admin/i,
      ),
    ).toHaveTextContent(
      "This runs as an organization admin, not as one of your keys.",
    );
  });

  it("opens on the tool a link names", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/dashboard/gateway/mcp?tab=playground&tool=crm-tools__find_account",
    });
    expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
      "crm-tools__find_account",
    );
  });

  it("runs the tool with the typed JSON arguments", async () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/dashboard/gateway/mcp?tab=playground&tool=support-tools__search_docs",
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: "Arguments (JSON)" }),
      {
        target: { value: '{"query": "refund"}' },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() =>
      expect(testMutate.mock.calls[0][0]).toEqual({
        gatewayId: "gw-1",
        name: "support-tools__search_docs",
        arguments: { query: "refund" },
      }),
    );
  });

  it("names the operator guard on the result and does not deny the org's MCP guardrails", async () => {
    testMutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess({
        content: [{ type: "text", text: "2 articles" }],
        duration_ms: 42,
        guardrail_pre: "pass",
        guardrail_post: "pass",
      }),
    );
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/dashboard/gateway/mcp?tab=playground&tool=support-tools__search_docs",
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    // The guard results are label / value rows, not status chips.
    const pre = await screen.findByText("Operator guard, pre");
    expect(pre.nextSibling).toHaveTextContent("pass");
    const post = screen.getByText("Operator guard, post");
    expect(post.nextSibling).toHaveTextContent("pass");
    expect(document.body.textContent).not.toMatch(
      /guardrails are not applied/i,
    );
    expect(document.body.textContent).not.toMatch(/Pre-check|Post-check/);
  });

  it("says running needs MCP on and an Owner or Admin, not an agent's call", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />);
    expect(
      screen.getByText(/A run invokes the tool on its server/i),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/as an agent's call would/i);
    expect(document.body.textContent).not.toMatch(/admin test path/i);
  });

  it("ignores a link to a tool the servers do not list", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: "/dashboard/gateway/mcp?tab=playground&tool=gone__old_tool",
    });
    expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue("");
    expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
    const invalid = warn.mock.calls.filter((c) =>
      /is invalid/.test(String(c[0])),
    );
    warn.mockRestore();
    expect(invalid).toHaveLength(0);
  });

  it("refuses arguments that are not JSON, before calling", () => {
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/dashboard/gateway/mcp?tab=playground&tool=support-tools__search_docs",
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: "Arguments (JSON)" }),
      {
        target: { value: "{query: refund" },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByText(/Invalid JSON/)).toBeInTheDocument();
    expect(testMutate).not.toHaveBeenCalled();
  });

  it.each([
    ["a Member", 3],
    ["a Viewer", 1],
    ["a user whose level is not loaded", null],
  ])(
    "shows Run disabled, saying why, for %s; picking a tool stays open",
    (_, level) => {
      org.level = level;
      renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
        route:
          "/dashboard/gateway/mcp?tab=playground&tool=crm-tools__find_account",
      });
      const run = screen.getByRole("button", { name: "Run" });
      expect(run).toBeDisabled();
      expect(run.closest('[aria-label="Owner or Admin only"]')).not.toBeNull();
      expect(screen.getByRole("combobox")).toBeEnabled();
      expect(testMutate).not.toHaveBeenCalled();
    },
  );

  it.each(ADMIN_LEVELS)("lets %s run a chosen tool", (_, level) => {
    org.level = level;
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route:
        "/dashboard/gateway/mcp?tab=playground&tool=crm-tools__find_account",
    });
    expectEditable(screen.getByRole("button", { name: "Run" }));
  });
});

// An app drawer's "Open in MCP tools" carries the tool, the arguments typed
// there and its last run in this tab's memory; the location state holds an id.
describe("PlaygroundTab opened from an app's drawer", () => {
  const openedWith = (state) =>
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
      route: {
        pathname: "/dashboard/gateway/mcp",
        search:
          "?tab=playground&tool=crm-tools__find_account&from=crm-tools&fromName=CRM+Tools",
        state,
      },
    });
  const carried = (fields) => {
    const id = newCarryId();
    carryRun(id, fields);
    return carriedRunLinkState(id);
  };
  const opened = (fields) => openedWith(carried(fields));

  it("opens on the drawer's tool with the arguments typed there", () => {
    opened({
      tool: "crm-tools__find_account",
      argsText: '{\n  "query": "acme"\n}',
    });
    expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
      "find_account",
    );
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(
      '{\n  "query": "acme"\n}',
    );
    expect(
      screen.getByRole("link", { name: "Back to CRM Tools" }),
    ).toHaveAttribute("href", "/dashboard/gateway/connectors?app=crm-tools");
  });

  it("shows the drawer's last run of the tool as its result", () => {
    opened({
      tool: "crm-tools__find_account",
      argsText: '{"query":"acme"}',
      run: {
        args: { query: "acme" },
        response: {
          content: [{ type: "text", text: "Acme Corp" }],
          duration_ms: 4,
        },
      },
    });
    expect(
      screen.getByText("Submitted tool: find_account"),
    ).toBeInTheDocument();
    expect(screen.getByText(/"query": "acme"/)).toBeInTheDocument();
    expect(screen.getByText("Acme Corp")).toBeInTheDocument();
    expect(screen.getByText("Success")).toBeInTheDocument();
    expect(testMutate).not.toHaveBeenCalled();
  });

  it("runs the carried arguments when Run is pressed", async () => {
    opened({
      tool: "crm-tools__find_account",
      argsText: '{"query":"acme"}',
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() =>
      expect(testMutate.mock.calls[0][0]).toEqual({
        gatewayId: "gw-1",
        name: "crm-tools__find_account",
        arguments: { query: "acme" },
      }),
    );
  });

  it("reads the carried arguments once: opening the entry again finds none", () => {
    const state = carried({
      tool: "crm-tools__find_account",
      argsText: '{"query":"acme"}',
    });
    const first = openedWith(state);
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(
      '{"query":"acme"}',
    );
    first.unmount();
    openedWith(state);
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue("{}");
  });

  it("ignores arguments written into the history entry itself", () => {
    openedWith({
      carriedRun: {
        tool: "crm-tools__find_account",
        argsText: '{"query":"from history"}',
        result: {
          arguments: { query: "from history" },
          response: { content: [{ type: "text", text: "Acme Corp" }] },
        },
      },
    });
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue("{}");
    expect(screen.queryByText(/Submitted tool/)).toBeNull();
  });

  it("ignores arguments carried for another tool", () => {
    opened({
      tool: "support-tools__search_docs",
      argsText: '{"query":"other"}',
    });
    expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue("{}");
    expect(screen.queryByText(/Submitted tool/)).toBeNull();
  });
});

const ECHO = {
  name: "e2e-echo__echo",
  server_id: "e2e-echo",
  title: "Echo a message",
  input_schema: {
    type: "object",
    properties: {
      text: { type: "string", title: "Message", description: "What to echo." },
      count: { type: "integer", title: "Repeat count" },
      api_key: { type: "string", title: "API key" },
    },
    required: ["text"],
  },
};
const ECHO_ROUTE =
  "/dashboard/gateway/mcp?tab=playground&tool=e2e-echo__echo&from=echo";

function HandoffView() {
  const location = useLocation();
  return (
    <>
      <output data-testid="handoff-entry">{JSON.stringify(location)}</output>
      <PlaygroundTab gatewayId="gw-1" />
    </>
  );
}

function handoff(payload) {
  const id = newCarryId();
  carryRun(id, { tool: ECHO.name, ...payload });
  const state = carriedRunLinkState(id);
  const [pathname, search] = ECHO_ROUTE.split("?");
  const route = { pathname, search: `?${search}`, state };
  return { ...renderMcp(<HandoffView />, { route }), route };
}

it("shows the live human tool name and named schema fields, validates, and runs only the scoped ID on request", () => {
  query.data = [ECHO];
  handoff({ argsText: '{"count":2}' });
  expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
    "Echo a message",
  );
  expect(screen.getByLabelText(/Message/)).toHaveValue("");
  expect(screen.getByText("What to echo.")).toBeInTheDocument();
  expect(screen.getByLabelText("Repeat count")).toHaveValue("2");
  expect(screen.queryByLabelText("Input schema")).toBeNull();
  expect(screen.queryByLabelText("Arguments (JSON)")).toBeNull();
  const run = screen.getByRole("button", { name: "Run" });
  expect(run).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/Message/), {
    target: { value: "hello" },
  });
  fireEvent.change(screen.getByLabelText("Repeat count"), {
    target: { value: "1.5" },
  });
  fireEvent.click(run);
  expect(screen.getByText("Enter a whole number.")).toBeInTheDocument();
  expect(testMutate).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Repeat count"), {
    target: { value: "2" },
  });
  fireEvent.click(run);
  expect(testMutate).toHaveBeenCalledExactlyOnceWith(
    {
      gatewayId: "gw-1",
      name: ECHO.name,
      arguments: { text: "hello", count: 2 },
    },
    expect.any(Object),
  );
  expect(screen.getByText("Submitted tool: Echo a message")).toBeVisible();
  expect(screen.queryByText(`Submitted tool: ${ECHO.name}`)).toBeNull();
});

it("keeps a JSON draft that cannot be represented without losing fields", () => {
  query.data = [ECHO];
  const draft = '{"filters":{"tags":["recent"]}}';
  handoff({ argsText: draft });
  expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(draft);
  fireEvent.click(screen.getByRole("button", { name: "Edit as a form" }));
  expect(screen.getByText(/cannot be shown as a form/)).toBeInTheDocument();
  expect(screen.getByLabelText("Arguments (JSON)")).toHaveValue(draft);
  expect(testMutate).not.toHaveBeenCalled();
});

it("uses the refetched title and never leaves a removed tool runnable", () => {
  query.data = [ECHO];
  refetch.mockImplementation(() => {
    query.isFetching = true;
  });
  const view = handoff({ argsText: '{"text":"ordinary draft"}' });
  expect(refetch).toHaveBeenCalledOnce();
  view.rerender(<HandoffView />);
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  query.isFetching = false;
  query.data = [{ ...ECHO, title: "Renamed live title" }];
  view.rerender(<HandoffView />);
  expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
    "Renamed live title",
  );
  expect(screen.getByLabelText(/Message/)).toHaveValue("ordinary draft");
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  expect(testMutate).toHaveBeenCalledExactlyOnceWith(
    {
      gatewayId: "gw-1",
      name: ECHO.name,
      arguments: { text: "ordinary draft" },
    },
    expect.any(Object),
  );
  testMutate.mockClear();
  query.data = [];
  view.rerender(<HandoffView />);
  expect(
    screen.getByText(
      "This tool isn't in the gateway's current list. Choose another tool or go back.",
    ),
  ).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue("");
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  expect(testMutate).not.toHaveBeenCalled();
});

it("ignores a cold URL's forged tool label and credential or argument values", () => {
  query.data = [ECHO];
  renderMcp(<PlaygroundTab gatewayId="gw-1" />, {
    route: `${ECHO_ROUTE}&title=FORGED-TITLE&toolLabel=FORGED-LABEL&text=FORGED-ARGUMENT&api_key=sk-test-synthetic-0001`,
  });
  expect(screen.getByRole("combobox", { name: "Tool" })).toHaveValue(
    "Echo a message",
  );
  expect(screen.getByLabelText(/Message/)).toHaveValue("");
  expect(screen.getByLabelText("API key")).toHaveValue("");
  const run = screen.getByRole("button", { name: "Run" });
  expect(run).toBeDisabled();
  expect(screen.queryByDisplayValue(/FORGED|sk-test-synthetic/)).toBeNull();
  expect(testMutate).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText(/Message/), {
    target: { value: "user-entered message" },
  });
  fireEvent.click(run);
  expect(testMutate).toHaveBeenCalledExactlyOnceWith(
    {
      gatewayId: "gw-1",
      name: ECHO.name,
      arguments: { text: "user-entered message" },
    },
    expect.any(Object),
  );
});

it("carries only the safe draft and result, reminds about re-entry and clears the carry on reload", () => {
  query.data = [ECHO];
  const storage = vi.spyOn(Storage.prototype, "setItem");
  try {
    const first = handoff({
      argsText: '{"text":"ordinary draft","api_key":"sk-test-synthetic-0001"}',
      run: {
        args: { text: "ordinary draft", api_key: "sk-test-synthetic-0002" },
        response: {
          content: [{ type: "text", text: "previous small answer" }],
        },
      },
    });
    expect(screen.getByLabelText(/Message/)).toHaveValue("ordinary draft");
    expect(screen.getByLabelText("API key")).toHaveValue("");
    expect(
      screen.getByText("Enter sensitive values again before running."),
    ).toBeInTheDocument();
    expect(screen.getByText("previous small answer")).toBeInTheDocument();
    expect(screen.getByTestId("handoff-entry")).toHaveTextContent(
      '"state":null',
    );
    expect(screen.getByTestId("handoff-entry")).not.toHaveTextContent(
      /ordinary draft|previous small answer|sk-test-synthetic/,
    );
    expect(document.body).not.toHaveTextContent(/sk-test-synthetic/);
    expect(storage).not.toHaveBeenCalled();
    first.unmount();
    renderMcp(<PlaygroundTab gatewayId="gw-1" />, { route: first.route });
    expect(screen.getByLabelText(/Message/)).toHaveValue("");
    expect(screen.queryByText("previous small answer")).toBeNull();
    expect(screen.queryByText(/Enter sensitive values again/)).toBeNull();
    expect(testMutate).not.toHaveBeenCalled();
  } finally {
    storage.mockRestore();
  }
});

it("checks known handoff policy and confirms a destructive call before sending it", async () => {
  query.data = [{ ...ECHO, annotations: { destructiveHint: true } }];
  catalog.apps.push({
    id: "echo",
    name: "Echo",
    servers: [
      {
        server_id: ECHO.server_id,
        tools: [{ name: "echo", access: "denied" }],
      },
    ],
  });
  const view = handoff({ argsText: '{"text":"hello"}' });
  expect(
    screen.getByText(
      "The gateway blocks Echo a message, so it can't run here.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  catalog.apps.at(-1).servers[0].tools[0].access = "approval_required";
  view.rerender(<HandoffView />);
  expect(
    screen.getByText(
      "An agent's call needs approval. You can't run this tool in this test.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
  catalog.apps.at(-1).servers[0].tools[0].access = "allowed";
  view.rerender(<HandoffView />);
  expect(
    screen.getByText("Echo a message can delete or overwrite data in Echo."),
  ).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  const dialog = screen.getByRole("dialog", { name: "Run Echo a message?" });
  expect(testMutate).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(dialog).not.toBeInTheDocument());
  expect(testMutate).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  fireEvent.click(screen.getByRole("button", { name: "Run Echo a message" }));
  expect(testMutate).toHaveBeenCalledExactlyOnceWith(
    { gatewayId: "gw-1", name: ECHO.name, arguments: { text: "hello" } },
    expect.any(Object),
  );
});

it("consumes a new handoff even when the same tool is already open", () => {
  query.data = [ECHO];
  const id = newCarryId();
  carryRun(id, {
    tool: ECHO.name,
    argsText: '{"text":"new draft"}',
    run: {
      args: { text: "new draft" },
      response: { content: [{ type: "text", text: "new answer" }] },
    },
  });
  renderMcp(
    <>
      <Link to={ECHO_ROUTE} state={carriedRunLinkState(id)}>
        Open a new draft
      </Link>
      <HandoffView />
    </>,
    { route: ECHO_ROUTE },
  );
  fireEvent.change(screen.getByLabelText(/Message/), {
    target: { value: "previous draft" },
  });
  fireEvent.click(screen.getByRole("link", { name: "Open a new draft" }));
  expect(screen.getByLabelText(/Message/)).toHaveValue("new draft");
  expect(screen.getByText("new answer")).toBeInTheDocument();
  expect(screen.getByTestId("handoff-entry")).toHaveTextContent('"state":null');
  expect(testMutate).not.toHaveBeenCalled();
});
