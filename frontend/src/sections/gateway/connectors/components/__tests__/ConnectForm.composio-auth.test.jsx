import React, { useState } from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../../mcp/testing/renderMcp";
import { appAuthBadge, authOptions, filterApps } from "../../catalog-model";
import { addRequestBody } from "../../connect-request";
import ConnectForm from "../ConnectForm";
import IntegrationsFilterBar from "../IntegrationsFilterBar";

const { add, start } = vi.hoisted(() => ({ add: vi.fn(), start: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../hooks/useConnectorCatalog", () => ({
  CATALOG_QUERY_KEY: ["connector-catalog"],
  useRefreshConnectorState: () => vi.fn(),
  useAddConnector: () => ({ add, isPending: false }),
  useStoreConnectorKey: () => ({ store: vi.fn(), isPending: false }),
}));
vi.mock("../../hooks/useMyConnections", () => ({
  useStartConnect: () => ({ start, pending: null }),
}));

const PARALLEL_MANAGED = {
  id: "managed",
  managed_ready: true,
  connect: {
    served: true,
    state: "ready",
  },
  credential: {
    mode: "none",
    kind: "managed_vendor",
    label: "Managed by Future AGI",
    managed_by_platform: true,
    managed_by: "futureagi",
    managed_ready: true,
    billing_model: "managed_mcp_credits",
    requires_user_key: false,
  },
};

const PARALLEL_API_KEY = {
  id: "api-key",
  credential: {
    mode: "shared",
    kind: "api_key",
    label: "Parallel Search API key",
  },
};

const PARALLEL_APP = {
  id: "parallel-search",
  name: "Parallel Search",
  default_provider: "managed",
  auth_modes: ["managed_vendor", "api_key"],
  default_auth_mode: "managed_vendor",
  supports_managed_instant: true,
  supports_platform_oauth: false,
  supports_custom_oauth: false,
  supports_api_key: true,
  providers: [PARALLEL_MANAGED, PARALLEL_API_KEY],
};

const GITHUB_OAUTH = {
  id: "oauth",
  credential: {
    mode: "per_user",
    kind: "oauth2",
    label: "GitHub OAuth",
  },
  connect: {
    served: true,
    state: "ready",
    one_click_ready: true,
    modes: ["user", "agent"],
  },
};

const GITHUB_PAT = {
  id: "remote-pat",
  credential: {
    mode: "shared",
    kind: "bearer",
    label: "Personal access token",
  },
};

const GITHUB_APP = {
  id: "github",
  name: "GitHub",
  default_provider: "oauth",
  auth_modes: ["oauth2", "api_key"],
  default_auth_mode: "oauth2",
  supports_managed_instant: false,
  supports_platform_oauth: true,
  supports_custom_oauth: true,
  supports_api_key: true,
  providers: [GITHUB_OAUTH, GITHUB_PAT],
};

const LINEAR_OAUTH = {
  id: "mcp",
  credential: {
    mode: "per_user",
    kind: "mcp_oauth",
    label: "Linear OAuth",
  },
  connect: {
    served: true,
    state: "ready",
    one_click_ready: true,
    modes: ["user"],
  },
};

const LINEAR_API_KEY = {
  id: "api-key",
  credential: {
    mode: "shared",
    kind: "api_key",
    label: "Linear API key",
  },
};

const LINEAR_APP = {
  id: "linear",
  name: "Linear",
  default_provider: "mcp",
  auth_modes: ["mcp_oauth", "api_key"],
  default_auth_mode: "mcp_oauth",
  supports_managed_instant: false,
  supports_platform_oauth: true,
  supports_custom_oauth: false,
  supports_api_key: true,
  providers: [LINEAR_OAUTH, LINEAR_API_KEY],
};

const STRIPE_KEY_ONLY_APP = {
  id: "pinecone",
  name: "Pinecone",
  default_provider: "api-key",
  auth_modes: ["api_key"],
  default_auth_mode: "api_key",
  supports_managed_instant: false,
  supports_platform_oauth: false,
  supports_custom_oauth: false,
  supports_api_key: true,
  providers: [
    {
      id: "api-key",
      credential: {
        mode: "shared",
        kind: "api_key",
        label: "Pinecone API key",
      },
    },
  ],
};

function StatefulConnectForm({ app }) {
  const [providerId, setProviderId] = useState(app.default_provider);
  const provider =
    app.providers.find((item) => item.id === providerId) || app.providers[0];
  return (
    <ConnectForm
      gatewayId="gw-1"
      app={app}
      provider={provider}
      providers={app.providers}
      onProvider={setProviderId}
      mcp={{ state: "on" }}
    />
  );
}

StatefulConnectForm.propTypes = {
  app: PropTypes.shape({
    default_provider: PropTypes.string,
    providers: PropTypes.arrayOf(PropTypes.object),
  }).isRequired,
};

beforeEach(() => {
  add.mockReset();
  start.mockReset();
});

describe("Composio-class ConnectForm — Instant Managed & OAuth Dual-Mode", () => {
  it("enables Parallel Search in 1 click with zero API key POST and switches cleanly to BYO API key", async () => {
    add.mockResolvedValue({
      app: "parallel-search",
      provider: "managed",
      managed_by_platform: true,
      gateway_synced: true,
    });
    const user = userEvent.setup();
    renderMcp(<StatefulConnectForm app={PARALLEL_APP} />);

    // Default Instant Managed state: badge visible, zero password/API key input.
    expect(screen.getByTestId("managed-instant-panel")).toBeInTheDocument();
    expect(
      screen.getByText("No API key needed · Managed MCP"),
    ).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/API key/i)).not.toBeInTheDocument();

    const enableBtn = screen.getByRole("button", {
      name: "Enable Instantly — Managed by Future AGI",
    });
    expect(enableBtn).toBeEnabled();
    await user.click(enableBtn);

    expect(add).toHaveBeenCalledTimes(1);
    const [calledAppId, payload] = add.mock.calls[0];
    expect(calledAppId).toBe("parallel-search");
    expect(payload).toEqual({ provider: "managed", url_variables: {} });
    expect(payload.credential).toBeUndefined();

    // Also verify addRequestBody never emits credential for managed_vendor.
    expect(addRequestBody(PARALLEL_MANAGED, {}, "should-never-send")).toEqual({
      provider: "managed",
      url_variables: {},
    });

    // Switch to BYO API key.
    await user.click(
      screen.getByRole("button", { name: "Or use your own API key" }),
    );
    expect(
      screen.getByPlaceholderText("Paste your Parallel Search API key"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();

    // Switch back to Instant Managed.
    await user.click(
      screen.getByRole("button", { name: "Use Instant Managed (no API key)" }),
    );
    expect(
      screen.getByRole("button", {
        name: "Enable Instantly — Managed by Future AGI",
      }),
    ).toBeEnabled();
  });

  it("shows 1-Click OAuth default and dual-mode API Key toggle for GitHub & Linear", async () => {
    add.mockResolvedValue({
      app: "github",
      provider: "oauth",
      start_url: "/agentcc/mcp/oauth/start/",
      gateway_synced: true,
    });
    const user = userEvent.setup();
    renderMcp(<StatefulConnectForm app={GITHUB_APP} />);

    expect(screen.getByTestId("connect-mode-selector")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "1-Click OAuth (Recommended)" }),
    ).toHaveAttribute("aria-pressed", "true");
    const oauthBtn = screen.getByRole("button", {
      name: "Sign in with GitHub",
    });
    expect(oauthBtn).toBeEnabled();

    await user.click(oauthBtn);
    expect(add).toHaveBeenCalledWith(
      "github",
      expect.objectContaining({ provider: "oauth" }),
    );
    expect(add.mock.calls[0][1].credential).toBeUndefined();

    // Switch to API Key / Token mode.
    await user.click(screen.getByRole("button", { name: "API Key / Token" }));
    expect(
      screen.getByPlaceholderText("Paste your GitHub personal access token"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
  });

  it("renders Linear with 1-Click OAuth default and allows switching to API Key", async () => {
    const user = userEvent.setup();
    renderMcp(<StatefulConnectForm app={LINEAR_APP} />);

    expect(
      screen.getByRole("button", { name: "Sign in with Linear" }),
    ).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "API Key / Token" }));
    expect(
      screen.getByPlaceholderText("Paste your Linear API key"),
    ).toBeInTheDocument();
  });
});

describe("IntegrationsFilterBar Auth-Mode Pills & Catalog Filtering", () => {
  const catalog = [PARALLEL_APP, GITHUB_APP, LINEAR_APP, STRIPE_KEY_ONLY_APP];

  it("renders All | Instant managed | 1-Click OAuth | API Key pills and updates filter", async () => {
    const onChange = vi.fn();
    const user = userEvent.setup();
    renderMcp(
      <IntegrationsFilterBar
        filters={{
          view: "all",
          search: "",
          category: null,
          auth: null,
          availability: null,
        }}
        onChange={onChange}
        connectedCount={0}
        authOptions={authOptions(catalog)}
      />,
    );

    const bar = screen.getByTestId("auth-mode-filter-bar");
    expect(within(bar).getByRole("button", { name: "All" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await user.click(
      within(bar).getByRole("button", { name: "Instant managed" }),
    );
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ auth: "managed_vendor" }),
    );

    await user.click(
      within(bar).getByRole("button", { name: "1-Click OAuth" }),
    );
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ auth: "oauth" }),
    );

    await user.click(within(bar).getByRole("button", { name: "API Key" }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ auth: "api_key" }),
    );
  });

  it("filters apps accurately by managed_vendor, oauth, and api_key and computes crisp card badges", () => {
    expect(
      filterApps(catalog, { view: "all", auth: "managed_vendor" }).map(
        (a) => a.id,
      ),
    ).toEqual(["parallel-search"]);

    expect(
      filterApps(catalog, { view: "all", auth: "oauth" }).map((a) => a.id),
    ).toEqual(["github", "linear"]);

    expect(
      filterApps(catalog, { view: "all", auth: "api_key" }).map((a) => a.id),
    ).toEqual(["parallel-search", "github", "linear", "pinecone"]);

    expect(appAuthBadge(PARALLEL_APP)?.label).toBe("Instant");
    expect(appAuthBadge(GITHUB_APP)?.label).toBe("OAuth · Key");
    expect(appAuthBadge(STRIPE_KEY_ONLY_APP)?.label).toBe("API Key");
  });

  it("excludes BYO-only OAuth providers from 1-Click OAuth filter and labels them BYO OAuth", async () => {
    const byoSlack = {
      id: "slack",
      name: "Slack",
      default_provider: "oauth",
      supports_one_click_oauth: false,
      supports_custom_oauth: true,
      supports_api_key: true,
      providers: [
        {
          id: "oauth",
          credential: {
            mode: "per_user",
            kind: "oauth2",
            label: "Slack OAuth",
          },
          connect: {
            served: true,
            one_click_ready: false,
            state: "registration_required",
            own_app: {
              client_group: "slack",
              redirect_uri: "",
              required: true,
            },
          },
        },
        {
          id: "api-key",
          credential: { mode: "shared", kind: "api_key", label: "Slack token" },
        },
      ],
    };

    expect(appAuthBadge(byoSlack)?.label).toBe("BYO OAuth · Key");
    expect(
      filterApps([GITHUB_APP, byoSlack], { view: "all", auth: "oauth" }).map(
        (a) => a.id,
      ),
    ).toEqual(["github"]);
    expect(
      filterApps([GITHUB_APP, byoSlack], {
        view: "all",
        auth: "byo_oauth",
      }).map((a) => a.id),
    ).toEqual(["slack"]);

    renderMcp(<StatefulConnectForm app={byoSlack} />);
    expect(
      screen.getByRole("button", { name: "Bring Your Own OAuth App" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "1-Click OAuth (Recommended)" }),
    ).not.toBeInTheDocument();

    // A served OAuth card that omits connect.state === "ready" must NOT be
    // treated as 1-Click OAuth.
    const unreadyServedOAuth = {
      id: "notion",
      name: "Notion",
      default_provider: "mcp",
      providers: [
        {
          id: "mcp",
          credential: {
            mode: "per_user",
            kind: "mcp_oauth",
            label: "Notion OAuth",
          },
          connect: { served: true, configure_oauth: true },
        },
      ],
    };
    expect(appAuthBadge(unreadyServedOAuth)?.label).toBe("BYO OAuth");
    expect(
      filterApps([unreadyServedOAuth], { view: "all", auth: "oauth" }),
    ).toEqual([]);

    // A managed_vendor card that omits managed_ready and connect.state must NOT
    // be treated as ready.
    const omittedManaged = {
      id: "serper",
      name: "Serper",
      default_provider: "managed",
      providers: [
        {
          id: "managed",
          credential: {
            mode: "none",
            kind: "managed_vendor",
            label: "Managed",
          },
        },
      ],
    };
    expect(
      filterApps([omittedManaged], { view: "all", auth: "managed_vendor" }),
    ).toEqual([]);
  });

  it("renders SSRF-validated tenant URL host_selector fields and submits part_values for Okta", async () => {
    add.mockResolvedValue({
      app: "okta",
      provider: "futureagi-rest",
      server_id: "okta",
      credential: { connected: true },
      gateway_synced: true,
    });
    const oktaApp = {
      id: "okta",
      name: "Okta",
      default_provider: "futureagi-rest",
      providers: [
        {
          id: "futureagi-rest",
          kind: "rest",
          credential: {
            mode: "shared",
            kind: "api_key",
            label: "Okta API token",
            customer_parts: [
              {
                in: "header",
                name: "X-Okta-Domain-URL",
                kind: "host_selector",
                hosts: ["okta.com", "oktapreview.com"],
                host_match: "subdomain",
                placeholder: "https://your-org.okta.com",
                label: "Okta domain URL",
                help: "Your Okta organization domain.",
              },
            ],
          },
        },
      ],
    };

    const user = userEvent.setup();
    renderMcp(<StatefulConnectForm app={oktaApp} />);

    const domainInput = screen.getByTestId("connect-part-X-Okta-Domain-URL");
    const keyInput = screen.getByPlaceholderText("Paste your Okta API token");
    const submitBtn = screen.getByTestId("connect-primary-submit");

    // Enter API key without tenant domain -> submit stays disabled
    await user.type(keyInput, "okta-secret-token-12345");
    expect(submitBtn).toBeDisabled();

    // Off-domain / SSRF IP literal is rejected inline and keeps submit disabled
    await user.type(domainInput, "https://169.254.169.254");
    expect(screen.getByRole("alert")).toHaveTextContent(/IP address/i);
    expect(submitBtn).toBeDisabled();

    // Off-domain host outside Okta's vendor allowlist is also rejected inline
    await user.clear(domainInput);
    await user.type(domainInput, "https://evil.example.com");
    expect(screen.getByRole("alert")).toHaveTextContent(/okta\.com/i);
    expect(submitBtn).toBeDisabled();

    // Valid tenant domain enables submit and sends part_values in add payload
    await user.clear(domainInput);
    await user.type(domainInput, "https://acme.okta.com");
    expect(submitBtn).toBeEnabled();
    await user.click(submitBtn);

    expect(add).toHaveBeenCalledWith(
      "okta",
      expect.objectContaining({
        provider: "futureagi-rest",
        part_values: { "X-Okta-Domain-URL": "https://acme.okta.com" },
        credential: { value: "okta-secret-token-12345" },
      }),
    );
  });

  it("refuses Enable instantly when managed_ready is false and lets user switch to BYO API key", async () => {
    const unreadyManagedApp = {
      id: "tavily",
      name: "Tavily",
      default_provider: "managed",
      supports_managed_instant: false,
      providers: [
        {
          id: "managed",
          managed_ready: false,
          connect: {
            served: false,
            reason: "managed_vendor_key_not_configured",
          },
          credential: {
            mode: "none",
            kind: "managed_vendor",
            managed_by_platform: true,
            managed_ready: false,
          },
        },
        {
          id: "api-key",
          credential: {
            mode: "shared",
            kind: "api_key",
            label: "Tavily API key",
          },
        },
      ],
    };

    const user = userEvent.setup();
    renderMcp(<StatefulConnectForm app={unreadyManagedApp} />);
    expect(screen.getByTestId("managed-unavailable-panel")).toBeInTheDocument();
    expect(screen.getByTestId("connect-primary-submit")).toBeDisabled();
    expect(
      screen.queryByRole("button", {
        name: "Enable Instantly — Managed by Future AGI",
      }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("switch-to-byo-api-key"));
    expect(
      screen.getByPlaceholderText("Paste your Tavily API key"),
    ).toBeInTheDocument();
  });
});
