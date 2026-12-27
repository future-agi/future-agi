import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({
  rows: [],
  decide: vi.fn(),
  statusError: false,
  canEdit: true,
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true } },
    isError: state.statusError,
  }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: state.canEdit }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: state.decide, isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));
beforeEach(() => {
  state.statusError = false;
  state.canEdit = true;
  state.decide.mockReset().mockResolvedValue({});
  state.rows = ["a", "b"].map((suffix) => ({
    approval_id: `review-${suffix}`,
    tool: "mock/delete_file",
    agent_run_id: "same-run",
    virtual_server_id: "review",
    status: "pending",
    requested_at: "2026-01-01T00:00:00Z",
    expires_at: "2099-01-01T00:00:00Z",
    args_hash: suffix.repeat(64),
    // The arguments shown in full, so Approve is offered.
    call: {
      recorded: true,
      reason: "recorded",
      kind: "fields",
      args_hash: suffix.repeat(64),
      over_limit: false,
      fields: [{ name: "path", value: '"/tmp/example.txt"', type: "string" }],
    },
    principal: {
      kind: suffix === "a" ? "key" : "oauth",
      key_id: `key-${suffix}`,
      user_id: `user-${suffix}`,
      client_id: `client-${suffix}`,
    },
    arguments: { secret: "never-render-raw-arguments" },
  }));
});
// The 1122 ruling keeps raw ids off the screen: the card names the kind of
// caller and copies the fingerprint and ids from "Copy reference"; the dialog
// is one consequence line. The binding is still checked on the full values.
it("distinguishes argument and principal bindings by the caller kind and the copied reference, and posts only the reviewed ID", async () => {
  const writeText = vi.fn().mockResolvedValue();
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  render(<ApprovalsTab gatewayId="gw" />);
  const cards = screen.getAllByRole("article");
  for (const [index, suffix] of ["a", "b"].entries()) {
    const text = cards[index].textContent;
    expect(text).toContain(index === 0 ? "API key" : "MCP client");
    expect(text).not.toContain("never-render-raw-arguments");
    fireEvent.click(
      within(cards[index]).getByRole("button", { name: "Copy reference" }),
    );
    for (const value of [
      suffix.repeat(64),
      `key-${suffix}`,
      `user-${suffix}`,
      `client-${suffix}`,
    ])
      expect(writeText.mock.calls[index][0]).toContain(value);
  }
  fireEvent.click(within(cards[1]).getByRole("button", { name: "Approve" }));
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveTextContent("mock/delete_file");
  for (const value of ["b".repeat(64), "key-b", "user-b", "client-b"])
    expect(dialog).not.toHaveTextContent(value);
  expect(dialog).not.toHaveTextContent("never-render-raw-arguments");
  expect(state.decide).not.toHaveBeenCalled();
  fireEvent.click(
    within(dialog).getByRole("button", { name: "Approve tool call" }),
  );
  await waitFor(() =>
    expect(state.decide).toHaveBeenCalledExactlyOnceWith({
      approvalId: "review-b",
      decision: "approve",
      // The fingerprint of what was shown: this request's own.
      argsHash: "b".repeat(64),
    }),
  );
});
it("requires a reviewable fingerprint and principal before enabling approval", () => {
  state.rows[0].args_hash = "";
  state.rows[1].principal = null;
  render(<ApprovalsTab gatewayId="gw" />);
  for (const button of screen.getAllByRole("button", { name: "Approve" }))
    expect(button).toBeDisabled();
});
it("tells only a person who can decide that a request's identity is incomplete", () => {
  // The server leaves out the fingerprint of another person's request.
  delete state.rows[0].args_hash;
  const incomplete = "Request identity is incomplete. Refresh before deciding.";
  const { unmount } = render(<ApprovalsTab gatewayId="gw" />);
  expect(screen.getAllByText(incomplete)).toHaveLength(1);
  unmount();

  state.canEdit = false;
  render(<ApprovalsTab gatewayId="gw" />);
  expect(screen.getAllByRole("article")).toHaveLength(2);
  expect(screen.queryByText(incomplete)).toBeNull();
});
it("does not approve a binding that changed while confirmation was open", async () => {
  let refresh;
  const Refreshable = () => {
    const [, update] = React.useReducer((n) => n + 1, 0);
    refresh = update;
    return <ApprovalsTab gatewayId="gw" />;
  };
  render(<Refreshable />);
  fireEvent.click(
    within(screen.getAllByRole("article")[0]).getByRole("button", {
      name: "Approve",
    }),
  );
  state.rows = [{ ...state.rows[0], args_hash: "c".repeat(64) }];
  act(() => refresh());
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.getByRole("status")).toHaveTextContent(
    "This request changed. Review it again before deciding.",
  );
  expect(state.decide).not.toHaveBeenCalled();
});

it.each([
  ["approval status cannot be checked", { statusError: true }],
  ["the user loses permission", { canEdit: false }],
])("requires a new confirmation after %s", async (_scenario, unavailable) => {
  const tab = <ApprovalsTab gatewayId="gw" />;
  const { rerender } = render(tab);
  fireEvent.click(screen.getAllByRole("button", { name: "Approve" })[0]);
  expect(screen.getByRole("dialog")).toBeInTheDocument();

  Object.assign(state, unavailable);
  rerender(<ApprovalsTab gatewayId="gw" />);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

  state.statusError = false;
  state.canEdit = true;
  rerender(<ApprovalsTab gatewayId="gw" />);
  expect(screen.getAllByRole("button", { name: "Approve" })[0]).toBeEnabled();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(state.decide).not.toHaveBeenCalled();
});
