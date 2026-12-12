/* eslint-disable react/prop-types */
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const mockAuthState = { user: { organization_role: "Admin" } };

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuthState,
}));

vi.mock("src/sections/gateway/keys/KeyManagementSection", () => ({
  default: () => <div data-testid="mock-key-management">Keys</div>,
}));

import { GATEWAY_KEYS_AUDIT_HISTORY_PATH } from "src/api/accounts/organizationAuditLogs";
import GatewayKeys from "../GatewayKeys";

describe("GatewayKeys — key audit history link", () => {
  beforeEach(() => {
    mockAuthState.user = { organization_role: "Admin" };
  });

  it("shows a link to organization gateway key audit history for org admins", () => {
    render(
      <MemoryRouter>
        <GatewayKeys />
      </MemoryRouter>,
    );

    const link = screen.getByTestId("gateway-keys-audit-history-link");
    expect(link).toHaveAttribute("href", GATEWAY_KEYS_AUDIT_HISTORY_PATH);
    expect(link).toHaveTextContent(/View key audit history/i);
    expect(screen.getByTestId("mock-key-management")).toBeInTheDocument();
  });

  it("hides the organization audit history link for non-admin members", () => {
    mockAuthState.user = { organization_role: "Member" };

    render(
      <MemoryRouter>
        <GatewayKeys />
      </MemoryRouter>,
    );

    expect(
      screen.queryByTestId("gateway-keys-audit-history-link"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("mock-key-management")).toBeInTheDocument();
  });
});
