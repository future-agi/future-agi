import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The approval list sends every leaf of the stored call's arguments (its JSON
// path and its value as a JSON literal, for an email as for any other tool),
// who asked by name, who decided by name, and the call the agent made
// afterwards. The card and the decision dialog show it as text, and keep the
// fingerprint and IDs behind Copy reference.
const state = vi.hoisted(() => ({ rows: [] }));
// The tool-call explorer is on, so the used call's "Open in Tool calls" link
// has a tab to open (ApprovalsTab.explorerLink.test.jsx covers it off).
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true, tool_call_explorer: true } },
  }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../components/frame", async (importOriginal) => ({
  ...(await importOriginal()),
  // The chip's tone, readable in the DOM.
  // eslint-disable-next-line react/prop-types
  GatewayStatusChip: ({ tone, label }) => <span data-tone={tone}>{label}</span>,
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const HASH = "e".repeat(64);
const IDS = [HASH, "test-key-9", "test-run-9", "test-vs-9", "test-approval-9"];
const SCRIPT = "<script>window.__pwned = 1</script><b>Hi Bo</b>";
const base = (changes = {}) => ({
  approval_id: "test-approval-9",
  tool: "mailgun/send_message",
  agent_run_id: "test-run-9",
  virtual_server_id: "test-vs-9",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "test-key-9" },
  requested_by: {
    key_name: "Mail agent key",
    key_owner: "Ada Lovelace",
    agent_name: "test-mail-agent",
  },
  call: {
    recorded: true,
    reason: "recorded",
    kind: "fields",
    args_hash: HASH,
    over_limit: false,
    fields: [
      { name: "body.from", value: '"Ada <ada@example.test>"', type: "string" },
      { name: 'body["o:testmode"]', value: '"yes"', type: "string" },
      { name: "body.subject", value: '"Quarterly numbers"', type: "string" },
      { name: "body.text", value: JSON.stringify(SCRIPT), type: "string" },
      { name: "body.to", value: '"Bo <bo@example.test>"', type: "string" },
      { name: "domain_name", value: '"mg.example.test"', type: "string" },
    ],
  },
  ...changes,
});
// One argument line: its path, then its value.
const line = (name, value) => `${name}${value}`;
const card = (tool = "mailgun/send_message") =>
  screen.getByRole("article", { name: `Approval for ${tool}` });

const exactArguments = (scope) => {
  const disclosure = within(scope).getByText("Exact arguments", {
    selector: "summary",
  });
  fireEvent.click(disclosure);
  return within(disclosure.parentElement);
};

beforeEach(() => {
  delete window.__pwned;
  state.rows = [base()];
});

describe("approval call summary", () => {
  it("shows the email's to, from, subject, body and other arguments on the card", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    expect(el).toHaveTextContent(line("body.to", '"Bo <bo@example.test>"'));
    expect(el).toHaveTextContent(line("body.from", '"Ada <ada@example.test>"'));
    expect(el).toHaveTextContent(line("body.subject", '"Quarterly numbers"'));
    expect(el).toHaveTextContent(line("domain_name", '"mg.example.test"'));
    expect(el).toHaveTextContent(line('body["o:testmode"]', '"yes"'));
    expect(el).toHaveTextContent("These are the arguments that will be sent");
    expect(el).not.toHaveTextContent("keeps a fingerprint of this call's");
    for (const value of IDS) expect(el).not.toHaveTextContent(value);
  });

  it("renders HTML in a body as text, never as markup", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    expect(exactArguments(el).getByText(JSON.stringify(SCRIPT))).toBeVisible();
    expect(el.querySelector("script")).toBeNull();
    expect(el.querySelector("b")).toBeNull();
    expect(window.__pwned).toBeUndefined();
  });

  it("names who asked: the key, its owner and the agent", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(
      'Requested by: API key "Mail agent key" (owner: Ada Lovelace) · agent test-mail-agent',
    );
  });

  it("lists other tools' arguments as name: value text", () => {
    state.rows = [
      base({
        tool: "shopify/shopify_graphql_mutation",
        call: {
          recorded: true,
          reason: "recorded",
          kind: "fields",
          args_hash: HASH,
          over_limit: false,
          fields: [
            {
              name: "body.query",
              value: '"mutation { tagsAdd }"',
              type: "string",
            },
            { name: "body.dry", value: "false", type: "boolean" },
          ],
        },
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card("shopify/shopify_graphql_mutation");
    expect(exactArguments(el).getByText("mutation { tagsAdd }")).toBeVisible();
    expect(el).toHaveTextContent(line("body.dry", "false"));
    expect(el).not.toHaveTextContent("more");
  });

  it("says plainly when the arguments were not recorded", () => {
    state.rows = [base({ call: { recorded: false, reason: "not_recorded" } })];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(
      "This call's arguments were not recorded. Turn on full content capture to see them here.",
    );
    expect(within(card()).queryAllByTestId("approval-argument")).toHaveLength(
      0,
    );
  });

  it("says why recorded arguments that do not match are not shown", () => {
    state.rows = [base({ call: { recorded: false, reason: "not_matched" } })];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(
      "don't match its fingerprint (they may have been redacted), so they are not shown.",
    );
  });

  it("shows the same summary, requester and time in the approve dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(dialog).toHaveTextContent(line("body.to", '"Bo <bo@example.test>"'));
    expect(dialog).toHaveTextContent(
      line("body.subject", '"Quarterly numbers"'),
    );
    expect(
      exactArguments(dialog).getByText(JSON.stringify(SCRIPT)),
    ).toBeVisible();
    expect(dialog.querySelector("script")).toBeNull();
    expect(dialog).toHaveTextContent('API key "Mail agent key"');
    expect(dialog).toHaveTextContent("Requested:");
    for (const value of IDS) expect(dialog).not.toHaveTextContent(value);
  });

  it("shows the summary in the deny dialog too", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
    expect(dialog).toHaveTextContent(
      line("body.from", '"Ada <ada@example.test>"'),
    );
    for (const value of IDS) expect(dialog).not.toHaveTextContent(value);
  });
});

describe("approval decision and result", () => {
  it("names the person who decided only when their name is available", () => {
    const decider = "00000000-0000-4000-8000-00000000abcd";
    state.rows = [
      base({
        status: "denied",
        decided_by: decider,
        decided_by_name: "Grace Hopper",
        decided_at: "2026-01-01T00:01:00Z",
      }),
      base({
        approval_id: "test-approval-10",
        tool: "mailjet/send_email",
        status: "denied",
        decided_by: decider,
        decided_at: "2026-01-01T00:01:00Z",
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent("Denied by Grace Hopper at");
    expect(card("mailjet/send_email")).toHaveTextContent("Denied at");
    expect(document.body).not.toHaveTextContent(decider);
  });

  it("links the call the agent made after approval and shows its message id", () => {
    state.rows = [
      base({
        status: "used",
        decided_by_name: "Grace Hopper",
        decided_at: "2026-01-01T00:01:00Z",
        used_call: {
          call_id: 42,
          outcome: "success",
          recorded: true,
          message_id: "<test-1@mg.example.test>",
          summary: "Queued. Thank you.",
        },
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    expect(el).toHaveTextContent("Message ID: <test-1@mg.example.test>");
    expect(el).toHaveTextContent("Result: Queued. Thank you.");
    const link = within(el).getByRole("link", { name: "Open in Tool calls" });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=42$/);
  });

  it("says when the approved call's result was not recorded", () => {
    state.rows = [
      base({
        status: "used",
        used_call: { call_id: 7, outcome: "success", recorded: false },
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent("Its result was not recorded.");
  });

  it("gives each status its own chip", () => {
    const statuses = ["pending", "approved", "denied", "used"];
    state.rows = statuses.map((status, i) =>
      base({ approval_id: `test-a-${i}`, tool: `t/${status}`, status }),
    );
    state.rows.push(
      base({
        approval_id: "test-a-x",
        tool: "t/expired",
        status: "expired",
        expires_at: "2020-01-01T00:00:00Z",
      }),
    );
    render(<ApprovalsTab gatewayId="gw" />);
    const tones = [...statuses, "expired"].map((status) =>
      within(card(`t/${status}`))
        .getByText(
          status === "approved"
            ? "Approved · runs only when the agent calls again"
            : status.charAt(0).toUpperCase() + status.slice(1),
        )
        .getAttribute("data-tone"),
    );
    expect(tones).toEqual([
      "warning",
      "healthy",
      "error",
      "pending",
      "neutral",
    ]);
  });
});
