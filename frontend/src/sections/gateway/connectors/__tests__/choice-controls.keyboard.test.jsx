import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../mcp/testing/renderMcp";
import { InnerPillSwitch } from "../UnifiedMcpHubPanels";
import ConnectionScopePicker from "../components/ConnectionScopePicker";
import UniversalMcpModal from "../components/UniversalMcpModal";

// Keyboard behaviour of the Connectors choice controls: each group is a single
// Tab stop, arrow keys move inside it (radios also select), and disabled
// options are skipped.

const HUB_ITEMS = [
  { id: "overview", label: "Overview" },
  { id: "servers", label: "Servers", disabled: true },
  { id: "approvals", label: "Approvals", badgeCount: 3 },
];

function SubTabsHarness({ onChange }) {
  const [value, setValue] = useState("overview");
  return (
    <>
      <button type="button">before</button>
      <InnerPillSwitch
        ariaLabel="Hub sections"
        items={HUB_ITEMS}
        value={value}
        onChange={(next) => {
          onChange(next);
          setValue(next);
        }}
      />
      <button type="button">after</button>
    </>
  );
}

SubTabsHarness.propTypes = { onChange: PropTypes.func.isRequired };

function ScopeHarness({ onChange, disabled = false }) {
  const [value, setValue] = useState("personal");
  return (
    <>
      <button type="button">before</button>
      <ConnectionScopePicker
        value={value}
        defaultScope="personal"
        disabled={disabled}
        onChange={(next) => {
          onChange(next);
          setValue(next);
        }}
      />
      <button type="button">after</button>
    </>
  );
}

ScopeHarness.propTypes = {
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

const radioIn = (testId) =>
  within(screen.getByTestId(testId)).getByRole("radio");

describe("Connectors hub sub-tabs (InnerPillSwitch)", () => {
  it("is one Tab stop, arrows skip the disabled tab, Enter opens the focused tab", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    renderMcp(<SubTabsHarness onChange={onChange} />);

    const tablist = screen.getByRole("tablist", { name: "Hub sections" });
    const overview = screen.getByTestId("hub-subtab-overview");
    const servers = screen.getByTestId("hub-subtab-servers");
    const approvals = screen.getByTestId("hub-subtab-approvals");
    expect(within(tablist).getAllByRole("tab")).toHaveLength(3);
    expect(overview).toHaveAttribute("aria-selected", "true");
    expect(servers).toBeDisabled();
    expect(
      within(approvals).getByTestId("approvals-pending-count"),
    ).toHaveTextContent("3");

    await user.click(screen.getByRole("button", { name: "before" }));
    await user.tab();
    expect(overview).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "after" })).toHaveFocus();
    await user.tab({ shift: true });
    expect(overview).toHaveFocus();

    await user.keyboard("{ArrowRight}");
    expect(approvals).toHaveFocus();
    expect(onChange).not.toHaveBeenCalled();
    await user.keyboard("{Enter}");
    expect(onChange).toHaveBeenCalledWith("approvals");
    expect(approvals).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{ArrowLeft}");
    expect(overview).toHaveFocus();
    await user.keyboard("{End}");
    expect(approvals).toHaveFocus();
    await user.keyboard("{Home}");
    expect(overview).toHaveFocus();
    expect(servers).not.toHaveFocus();
  });
});

describe("ConnectionScopePicker keyboard", () => {
  it("is one Tab stop and arrow keys move and select", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    renderMcp(<ScopeHarness onChange={onChange} />);

    const group = screen.getByRole("radiogroup", {
      name: "Who can use this connection?",
    });
    expect(within(group).getAllByRole("radio")).toHaveLength(2);
    const personal = radioIn("connection-scope-option-personal");
    const workspace = radioIn("connection-scope-option-workspace");
    expect(personal).toBeChecked();

    await user.click(screen.getByRole("button", { name: "before" }));
    await user.tab();
    expect(personal).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "after" })).toHaveFocus();
    await user.tab({ shift: true });
    expect(personal).toHaveFocus();

    await user.keyboard("{ArrowRight}");
    expect(workspace).toHaveFocus();
    expect(workspace).toBeChecked();
    expect(onChange).toHaveBeenLastCalledWith("workspace");

    await user.keyboard("{ArrowLeft}");
    expect(personal).toHaveFocus();
    expect(personal).toBeChecked();
    expect(onChange).toHaveBeenLastCalledWith("personal");
  });

  it("takes the whole disabled group out of the tab order", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    renderMcp(<ScopeHarness onChange={onChange} disabled />);

    const personal = radioIn("connection-scope-option-personal");
    const workspace = radioIn("connection-scope-option-workspace");
    expect(personal).toBeDisabled();
    expect(workspace).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "before" }));
    await user.tab();
    expect(screen.getByRole("button", { name: "after" })).toHaveFocus();
    await user.click(screen.getByTestId("connection-scope-option-workspace"));
    expect(onChange).not.toHaveBeenCalled();
    expect(personal).toBeChecked();
  });
});

describe("UniversalMcpModal radio groups keyboard", () => {
  const renderModal = () =>
    renderMcp(
      <UniversalMcpModal
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com"
        personalCount={4}
        workspaceCount={3}
        personalTools={80}
        workspaceTools={62}
      />,
    );

  it("authentication mode is one Tab stop and arrow keys select", async () => {
    const user = userEvent.setup();
    renderModal();

    const group = screen.getByRole("radiogroup", {
      name: "Universal MCP authentication mode",
    });
    expect(within(group).getAllByRole("radio")).toHaveLength(2);
    const oauth = radioIn("universal-mcp-auth-oauth");
    const token = radioIn("universal-mcp-auth-token");
    const allApps = radioIn("universal-mcp-scope-all");
    expect(token).toBeChecked();

    await user.click(screen.getByTestId("copy-universal-mcp-url-btn"));
    await user.tab();
    expect(token).toHaveFocus();
    await user.tab();
    // The next stop is the visibility group, not the other auth option.
    expect(allApps).toHaveFocus();
    await user.tab({ shift: true });
    expect(token).toHaveFocus();

    await user.keyboard("{ArrowUp}");
    expect(oauth).toHaveFocus();
    expect(oauth).toBeChecked();
    expect(screen.getByTestId("universal-mcp-snippet")).not.toHaveTextContent(
      "Authorization: Bearer",
    );

    await user.keyboard("{ArrowDown}");
    expect(token).toHaveFocus();
    expect(token).toBeChecked();
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      "Authorization: Bearer",
    );
  });

  it("connection visibility is one Tab stop and arrow keys select", async () => {
    const user = userEvent.setup();
    renderModal();

    const group = screen.getByRole("radiogroup", {
      name: "Universal MCP connection visibility",
    });
    expect(within(group).getAllByRole("radio")).toHaveLength(2);
    const allApps = radioIn("universal-mcp-scope-all");
    const workspaceOnly = radioIn("universal-mcp-scope-workspace");
    expect(allApps).toBeChecked();

    await user.click(screen.getByTestId("copy-universal-mcp-url-btn"));
    await user.tab();
    await user.tab();
    expect(allApps).toHaveFocus();
    await user.keyboard("{ArrowRight}");
    expect(workspaceOnly).toHaveFocus();
    expect(workspaceOnly).toBeChecked();
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 3 Workspace apps · 62 tools",
    );

    await user.tab({ shift: true });
    // Shift+Tab leaves the group for the checked auth option.
    expect(radioIn("universal-mcp-auth-token")).toHaveFocus();
    await user.tab();
    expect(workspaceOnly).toHaveFocus();

    await user.keyboard("{ArrowLeft}");
    expect(allApps).toHaveFocus();
    expect(allApps).toBeChecked();
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 4 Personal + 3 Workspace apps · 142 tools",
    );
  });
});
