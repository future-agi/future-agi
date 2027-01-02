import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ApprovalPolicyFields from "../virtual/ApprovalPolicyFields";
import VirtualServerDrawer from "../virtual/VirtualServerDrawer";
import { approvalStoreMissing, NO_APPROVAL_STORE } from "./approvalStore";

// The real drawer over a mocked HTTP client: what the gateway status says
// about the store decides whether approvals can be switched on.
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: http.get, post: http.post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: () => {} }));
const role = vi.hoisted(() => ({ canEdit: true }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit, disabledReason: "" }),
}));

const REFUSING = /Every call that needs approval is refused now/;

const open = (features, approval) => {
  http.get.mockResolvedValue({
    data: {
      result: {
        enabled: true,
        servers: [],
        features: { approvals: true, virtual_servers: true, ...features },
      },
    },
  });
  http.post.mockResolvedValue({
    data: { result: { version: 2, gateway_synced: true } },
  });
  renderMcp(
    <VirtualServerDrawer
      open
      onClose={() => {}}
      slug="shop"
      entry={{
        title: "Shop",
        members: ["stock"],
        ...(approval && { approval }),
      }}
      gatewayId="gw-1"
      baseUrl="http://localhost:8090/v1"
      serverIds={["stock"]}
      tools={[
        {
          name: "stock__set_stock",
          server_id: "stock",
          upstream_name: "set_stock",
        },
      ]}
      keys={[]}
      takenSlugs={["shop"]}
    />,
  );
};
const field = () => screen.findByRole("combobox", { name: "Require approval" });

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  role.canEdit = true;
});

describe("approvals on a gateway without a store for them", () => {
  it("greys the switch out and says why, with the guide", async () => {
    open({ approval_store: false });
    const notice = await screen.findByTestId("approval-store-missing");
    expect(notice).toHaveTextContent(NO_APPROVAL_STORE);
    expect(
      within(notice).getByRole("link", { name: "How to set it up" }),
    ).toHaveAttribute(
      "href",
      expect.stringContaining("INSTALLATION.md#tool-approvals-on-standalone"),
    );
    expect(await field()).toHaveAttribute("aria-disabled", "true");
    expect(await field()).toHaveTextContent("No tools");
  });

  it("shows a rule that is on, says its calls are refused, and switches it off", async () => {
    open({ approval_store: false }, { require: "write", validity: "once" });
    // It says what No tools means, not only that it is possible.
    expect(await screen.findByText(REFUSING)).toHaveTextContent(
      "An Owner or Admin can choose No tools: the tools then run without approval.",
    );
    expect(screen.queryByText(NO_APPROVAL_STORE)).toBeNull();
    expect(screen.queryByText(/will wait for approval/)).toBeNull();
    expect(
      screen.getByText("1 of 1 tool candidate will be refused"),
    ).toBeVisible();

    const select = await field();
    expect(select).not.toHaveAttribute("aria-disabled", "true");
    expect(select).toHaveTextContent(/Every tool that is not read-only/);
    fireEvent.mouseDown(select);
    // The other rules would refuse calls too, so only No tools is offered.
    expect(
      screen.getByRole("option", { name: "Selected tools" }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByRole("option", { name: "No tools" }));
    fireEvent.click(screen.getByRole("button", { name: /^save/i }));
    await waitFor(() => expect(http.post).toHaveBeenCalled());
    expect(
      http.post.mock.calls[0][1].mcp.virtual_servers.shop.approval,
    ).toMatchObject({ require: "none" });
  });

  it("leaves a way back when the store goes away before the save", async () => {
    const onChange = vi.fn();
    const fields = (storeMissing) => (
      <ApprovalPolicyFields
        storeMissing={storeMissing}
        toolsPreview={[{ ref: "stock/set_stock", names: ["stock/set_stock"] }]}
        onChange={onChange}
      />
    );
    const { rerender } = renderMcp(fields(false));
    fireEvent.mouseDown(await field());
    fireEvent.click(
      screen.getByRole("option", { name: /^Every tool that is not read-only/ }),
    );
    rerender(fields(true));

    // It was never saved, so nothing is refused.
    expect(screen.getByText(NO_APPROVAL_STORE)).toBeVisible();
    expect(screen.queryByText(/refused/)).toBeNull();
    expect(
      screen.getByText("1 of 1 tool candidate would need approval"),
    ).toBeVisible();
    const select = await field();
    expect(select).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseDown(select);
    expect(
      screen.getByRole("option", { name: /^Every tool that is not read-only/ }),
    ).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.click(screen.getByRole("option", { name: "No tools" }));
    expect(onChange).toHaveBeenLastCalledWith({ require: "none" }, "");
    expect(await field()).toHaveAttribute("aria-disabled", "true");
  });

  it("offers a member nothing to change", async () => {
    role.canEdit = false;
    open({ approval_store: false }, { require: "write", validity: "once" });
    expect(await screen.findByText(REFUSING)).toBeVisible();
    expect(await field()).toHaveAttribute("aria-disabled", "true");
  });

  it.each([
    ["the gateway has a store", { approval_store: true }],
    ["the gateway does not say", {}],
  ])("changes nothing when %s", async (_label, features) => {
    open(features);
    const select = await field();
    expect(select).not.toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByTestId("approval-store-missing")).toBeNull();
    fireEvent.mouseDown(select);
    fireEvent.click(screen.getByRole("option", { name: "Selected tools" }));
    expect(await field()).toHaveTextContent("Selected tools");
  });
});

describe("approvalStoreMissing", () => {
  const data = { features: { approval_store: false } };
  it("is true only for a status that says so", () => {
    expect(approvalStoreMissing({ data })).toBe(true);
    expect(approvalStoreMissing({ data, isError: true })).toBe(false);
    expect(approvalStoreMissing({ data, isLoading: true })).toBe(false);
    expect(approvalStoreMissing({ data: { features: {} } })).toBe(false);
    expect(approvalStoreMissing(undefined)).toBe(false);
  });
});
