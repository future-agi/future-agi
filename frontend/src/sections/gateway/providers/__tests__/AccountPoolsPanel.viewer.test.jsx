// Connected accounts by role. The server refuses a Viewer every write
// ("Write access denied to this workspace", accounts/authentication.py), so no
// sign-in opens for one; a Member connects their own account.
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import AccountPoolsPanel from "../AccountPoolsPanel";
import ConnectedAccountsPage from "../ConnectedAccountsPage";
import {
  GATEWAY_ACCOUNTS_NOTICE,
  GATEWAY_ADMIN_NOTICE,
  GATEWAY_VIEWER_ACCOUNTS_REASON,
} from "../../constants/gatewayAdmin";
import { renderMcp } from "../../mcp/testing/renderMcp";

const state = vi.hoisted(() => ({ level: 1, accounts: [] }));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.level }),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async (url) => ({
      data: url.endsWith("/models")
        ? { object: "list", models: [], data: [] }
        : {
            accounts: state.accounts,
            policy: {
              strategy: "cache_sticky_balanced",
              fallback_to_byok: true,
            },
          },
    })),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

const OWN_ACCOUNT = {
  id: "acc-1",
  provider: "anthropic",
  label: "My Claude",
  auth_type: "oauth2",
  scope: "personal",
  status: "active",
  owner_user_id: "u1",
};

const show = async (level) => {
  state.level = level;
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AuthContext.Provider value={{ user: { id: "u1" }, authenticated: true }}>
        <AccountPoolsPanel canEdit={level >= 8} hideHeader />
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
  if (state.accounts.length) await screen.findByText("My Claude");
  else await screen.findByTestId("pool-empty-state");
};

const connectButtons = () =>
  screen
    .getAllByRole("button")
    .filter((button) =>
      /^(featured-oauth-btn|more-oauth-btn|pool-group-add)-/.test(
        button.dataset.testid || "",
      ),
    );

describe("AccountPoolsPanel by role", () => {
  beforeEach(() => {
    state.accounts = [];
  });

  it("switches every sign-in off for a Viewer and says why", async () => {
    await show(1);

    expect(connectButtons().length).toBeGreaterThan(4);
    connectButtons().forEach((button) => expect(button).toBeDisabled());
    expect(screen.getByText(GATEWAY_VIEWER_ACCOUNTS_REASON)).toBeVisible();
  });

  it("offers a Viewer no change of an account they connected before", async () => {
    state.accounts = [OWN_ACCOUNT];
    await show(1);

    expect(screen.getByTestId("pool-group-add-anthropic")).toBeDisabled();
    expect(
      screen.queryByTestId("connected-accounts-refresh-models-btn"),
    ).toBeNull();
    const row = screen.getByText("My Claude").closest("tr");
    const writes = [...row.querySelectorAll("button")].filter((button) =>
      /pause|limit|disconnect|remove|refresh|reconnect/i.test(
        button.getAttribute("aria-label") || button.textContent,
      ),
    );
    expect(writes.length).toBeGreaterThan(0);
    writes.forEach((button) => expect(button).toBeDisabled());
  });

  it("keeps the sign-in open for a Member", async () => {
    state.accounts = [OWN_ACCOUNT];
    await show(3);

    connectButtons().forEach((button) => expect(button).toBeEnabled());
    expect(screen.queryByText(GATEWAY_VIEWER_ACCOUNTS_REASON)).toBeNull();
    fireEvent.click(connectButtons()[0]);
    expect(await screen.findByRole("dialog")).toBeVisible();
  });

  it("names under the title only what stays with an Owner or Admin", async () => {
    state.level = 3;
    renderMcp(<ConnectedAccountsPage />);

    expect(await screen.findByText(GATEWAY_ACCOUNTS_NOTICE)).toBeVisible();
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
  });
});
