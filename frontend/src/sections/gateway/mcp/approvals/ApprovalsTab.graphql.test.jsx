import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// A Shopify mutation held for approval shows its whole GraphQL document and
// every variable as argument lines of text (never markup), on the card and in
// the confirm, with the virtual server named as the Tool calls tab names it. A new
// request whose call has not reached the console yet says it is on its way.
const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      mcp: {
        virtual_servers: {
          shopify: { id: "vs_test_shopify", title: "Shopify store" },
        },
      },
    },
  }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const TOOL = "shopify/shopify_graphql_mutation";
const MARKUP = '<img src=x onerror="window.__pwned=1"><b>Hat</b>';
const DOCUMENT = `mutation tagsAdd($id: ID!, $tags: [String!]!) { tagsAdd(id: $id, tags: $tags) { node { id } userErrors { message } } } # ${MARKUP}`;
const FIELDS = [
  { name: "body.query", value: JSON.stringify(DOCUMENT), type: "string" },
  {
    name: "body.variables.id",
    value: '"gid://shopify/Product/1001"',
    type: "string",
  },
  { name: "body.variables.tags[0]", value: '"walk-r4"', type: "string" },
  {
    name: "body.variables.tags[1]",
    value: JSON.stringify(MARKUP),
    type: "string",
  },
];
const values = (scope) => {
  const disclosure = within(scope).getByText("Exact arguments", {
    selector: "summary",
  });
  fireEvent.click(disclosure);
  return within(disclosure.parentElement)
    .getAllByTestId("approval-argument")
    .map((el) => [
      within(el).getByTestId("approval-argument-name").textContent,
      within(el).getByTestId("approval-argument-value").textContent,
    ]);
};
// The exact view keeps every literal as sent; the document also reads
// unescaped in its own block below it.
const shown = FIELDS.map((field) => [field.name, field.value]);
const row = (changes = {}) => ({
  approval_id: "test-approval-shopify",
  tool: TOOL,
  agent_run_id: "test-run-1",
  virtual_server_id: "vs_test_shopify",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: "f".repeat(64),
  principal: { kind: "key", key_id: "test-key-1" },
  requested_by: { key_name: "Shop agent key" },
  call: {
    recorded: true,
    reason: "recorded",
    args_hash: "f".repeat(64),
    kind: "fields",
    over_limit: false,
    fields: FIELDS,
  },
  ...changes,
});
const card = () =>
  screen.getByRole("article", { name: `Approval for ${TOOL}` });

beforeEach(() => {
  delete window.__pwned;
  state.rows = [row()];
});

describe("GraphQL approval summary", () => {
  it("shows the operation, document and variables on the card as text", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    // The whole document and every variable, each a line of its own.
    expect(values(el)).toEqual(shown);
    expect(
      within(el).getByTestId("approval-argument-readable").textContent,
    ).toBe(DOCUMENT);
    expect(el).toHaveTextContent("These are the arguments that will be sent");
    expect(el).not.toHaveTextContent(/more|checked|summary/i);
    // Escaped text, never markup: no element was made from the arguments.
    expect(el.querySelector("img")).toBeNull();
    expect(el.querySelector("b")).toBeNull();
    expect(window.__pwned).toBeUndefined();
    expect(el).not.toHaveTextContent("were not recorded");
  });

  it("names the virtual server on the card and in the confirm", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent("Virtual server: Shopify store");
    expect(card()).not.toHaveTextContent("vs_test_shopify");
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    const summary = screen.getByTestId("approval-dialog-summary");
    expect(summary).toHaveTextContent("Virtual server: Shopify store");
    expect(values(summary)).toEqual(shown);
    expect(summary.querySelector("img")).toBeNull();
  });

  it("says a new request's arguments are on their way, not that they were lost", () => {
    state.rows = [
      row({ call: { recorded: false, reason: "awaiting_record" } }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(
      "The gateway is still sending this call's record. Its arguments appear here in a few seconds.",
    );
    expect(card()).not.toHaveTextContent("Turn on full content capture");
  });
});
