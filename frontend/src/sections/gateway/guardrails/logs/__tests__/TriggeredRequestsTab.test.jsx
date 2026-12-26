import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import TriggeredRequestsTab, { ACTIONS } from "../TriggeredRequestsTab";

const { get, navigate } = vi.hoisted(() => ({
  get: vi.fn(),
  navigate: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

// Two of the demo org's matched requests (GET request-logs/, trimmed).
const LOGS = {
  count: 43,
  results: [
    {
      id: "029f80a9",
      request_id: "01M5CAC8ZNP41AWX06CPRG4HJM",
      model: "gpt-4o-mini",
      started_at: "2026-10-20T09:30:45.621248Z",
      status_code: 403,
      error_message:
        "Request blocked by guardrail: keyword-blocklist — Blocked keywords found: internal only",
      guardrail_triggered: true,
      metadata: {
        guardrail_name: "keyword-blocklist",
        guardrail_action: "blocked",
        auth_key_name: "support-bot",
      },
    },
    {
      id: "075de131",
      request_id: "01M5CAC5KBKFVV6DSQNW819JCX",
      model: "gpt-4o-mini",
      started_at: "2026-10-20T09:30:41.000000Z",
      status_code: 200,
      error_message: "",
      guardrail_triggered: true,
      metadata: {
        guardrail_name: "prompt-injection",
        guardrail_action: "warned",
        guardrail_warnings:
          "prompt-injection: Potential prompt injection detected: instruction_override (score: 0.83)",
        auth_key_name: "triage",
      },
    },
  ],
};

describe("Guardrails > Logs", () => {
  beforeEach(() => {
    get.mockReset();
    navigate.mockReset();
    get.mockResolvedValue({ data: LOGS });
  });

  it("reads the matched requests without the gateway_id the request-logs contract refuses", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-029f80a9");
    const [url, config] = get.mock.calls[0];
    expect(url).toBe("/agentcc/request-logs/");
    expect(config.params).toEqual({
      guardrail_triggered: true,
      limit: 100,
      page: 1,
      ordering: "-started_at",
    });
    expect(screen.getByText(/43 requests/)).toBeInTheDocument();
  });

  it("shows the rule, what it did and why, for blocks and warnings alike", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const blocked = await screen.findByTestId("row-029f80a9");
    // Show the catalog name and keep the recorded ID behind the copy control.
    expect(within(blocked).getByText("Keyword blocklist")).toBeInTheDocument();
    expect(within(blocked).queryByText("keyword-blocklist")).toBeNull();
    expect(
      within(blocked).getByRole("button", { name: "Copy rule ID" }),
    ).toBeVisible();
    expect(within(blocked).getByText("Blocked")).toBeInTheDocument();
    expect(within(blocked).getByText("403")).toBeInTheDocument();
    expect(
      within(blocked).getByText("Blocked keywords found: internal only"),
    ).toBeInTheDocument();
    const warned = screen.getByTestId("row-075de131");
    expect(within(warned).getByText("Warned")).toBeInTheDocument();
    expect(
      within(warned).getByText(/Potential prompt injection detected/),
    ).toBeInTheDocument();
  });

  // Each row says what its checks did, coloured by it: the action the
  // gateway recorded, else the strongest action of the checks stored with
  // the request (block, then warn, then log). A block is a block whatever
  // the stage: the gateway refuses a blocked answer with a 403.
  it("shows each request's action, from the gateway's record or its checks, with an Action filter", async () => {
    const user = userEvent.setup();
    get.mockResolvedValue({
      data: {
        count: 4,
        results: [
          ...LOGS.results,
          {
            id: "c-block",
            request_id: "req-block",
            status_code: 403,
            guardrail_triggered: true,
            guardrail_results: [
              { name: "pii-detection", action: "warn" },
              { name: "secret-detection", action: "block" },
            ],
          },
          {
            id: "c-log",
            request_id: "req-log",
            status_code: 200,
            guardrail_triggered: true,
            guardrail_results: [{ name: "topic-restriction", action: "log" }],
          },
        ],
      },
    });
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const blocked = await screen.findByTestId("row-c-block");
    expect(within(blocked).getByText("Blocked")).toBeInTheDocument();
    expect(within(blocked).getByText("403")).toBeInTheDocument();
    expect(
      within(screen.getByTestId("row-c-log")).getByText("Logged"),
    ).toBeInTheDocument();
    expect(ACTIONS.blocked.tone).toBe("error");
    expect(ACTIONS.warned.tone).toBe("warning");
    expect(screen.queryByText(/not enforced/i)).toBeNull();

    const action = screen.getByRole("group", { name: "Action" });
    await user.click(within(action).getByRole("button", { name: "Logged" }));
    expect(screen.getByTestId("row-c-log")).toBeInTheDocument();
    expect(screen.queryByTestId("row-c-block")).toBeNull();
    await user.click(within(action).getByRole("button", { name: "Blocked" }));
    expect(screen.getByTestId("row-c-block")).toBeInTheDocument();
    expect(screen.getByTestId("row-029f80a9")).toBeInTheDocument();
    expect(screen.queryByTestId("row-c-log")).toBeNull();
  });

  // A row as GET request-logs/ answers it (test_api.py
  // test_list_request_logs_says_what_the_checks_did keeps the field there).
  it("names a redacted request, says why, and filters by it", async () => {
    const user = userEvent.setup();
    get.mockResolvedValue({
      data: {
        count: 3,
        results: [
          ...LOGS.results,
          {
            id: "ec5edf63",
            request_id: "01MAMHMB9RVTSVQ9J96HYM4B4F",
            model: "openai/gpt-4o-mini",
            started_at: "2026-12-24T17:29:54.744424Z",
            status_code: 200,
            error_message: "",
            guardrail_triggered: true,
            guardrail_results: [
              {
                mode: "enforce",
                name: "keyword-blocklist",
                score: 1,
                action: "redact",
                message: "Redacted blocklist matches (2 found)",
                outcome: "redacted",
                threshold: 0.8,
                policy_scope: "key",
              },
            ],
            metadata: {
              guardrail_name: "keyword-blocklist",
              guardrail_action: "redacted",
              auth_key_name: "c0-redact-key",
            },
          },
        ],
      },
    });
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    const row = await screen.findByTestId("row-ec5edf63");
    expect(within(row).getByText("Redacted")).toBeInTheDocument();
    expect(
      within(row).getByText("Redacted blocklist matches (2 found)"),
    ).toBeInTheDocument();
    expect(within(row).queryByText("No reason recorded")).toBeNull();

    const action = screen.getByRole("group", { name: "Action" });
    await user.click(within(action).getByRole("button", { name: "Redacted" }));
    expect(screen.getByTestId("row-ec5edf63")).toBeInTheDocument();
    expect(screen.queryByTestId("row-029f80a9")).toBeNull();
  });

  it("opens filtered to one rule from a rule's drawer link", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />, {
      route: "/dashboard/gateway/guardrails/logs?rule=prompt-injection",
    });
    await screen.findByTestId("row-075de131");
    expect(screen.queryByTestId("row-029f80a9")).toBeNull();
  });

  it("shows the rule from a drawer link while the requests are still loading", async () => {
    get.mockReturnValue(new Promise(() => {}));
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />, {
      route: "/dashboard/gateway/guardrails/logs?rule=prompt-injection",
    });
    expect(await screen.findByTestId("grid-loading")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Rule" })).toHaveTextContent(
      "Prompt injection",
    );
  });

  it("filters and searches by the rule's name, keeping its id for the link", async () => {
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await screen.findByTestId("row-029f80a9");
    await user.click(screen.getByRole("combobox", { name: "Rule" }));
    const options = (await screen.findAllByRole("option")).map(
      (option) => option.textContent,
    );
    expect(options).toEqual([
      "All rules",
      "Keyword blocklist",
      "Prompt injection",
    ]);
    await user.click(screen.getByRole("option", { name: "Prompt injection" }));
    expect(screen.queryByTestId("row-029f80a9")).toBeNull();
    expect(screen.getByTestId("row-075de131")).toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Rule" }));
    await user.click(screen.getByRole("option", { name: "All rules" }));
    await user.type(
      screen.getByPlaceholderText("Search rule, reason, model, request id"),
      "keyword block",
    );
    expect(screen.getByTestId("row-029f80a9")).toBeInTheDocument();
    expect(screen.queryByTestId("row-075de131")).toBeNull();
  });

  it("does not print the request id as content", async () => {
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await screen.findByText("Keyword blocklist");
    expect(screen.queryByText("01M5CAC8ZNP41AWX06CPRG4HJM")).toBeNull();
  });

  it("opens a row in the request logs", async () => {
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    await user.click(await screen.findByText("Keyword blocklist"));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/gateway/logs?request_id=01M5CAC8ZNP41AWX06CPRG4HJM",
    );
  });

  it("has one empty state, and an error state that is not an empty one", async () => {
    get.mockResolvedValueOnce({ data: { count: 0, results: [] } });
    const { unmount } = renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("No request has matched a rule yet"),
    ).toBeInTheDocument();
    unmount();

    get.mockRejectedValueOnce(new Error("boom"));
    renderPage(<TriggeredRequestsTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("Matched requests could not be loaded"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No request has matched a rule yet")).toBeNull();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Try again" }),
      ).toBeInTheDocument(),
    );
  });
});
