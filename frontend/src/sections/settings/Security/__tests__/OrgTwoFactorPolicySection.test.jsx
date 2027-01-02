import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import OrgTwoFactorPolicySection from "../OrgTwoFactorPolicySection";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  onStatusChange: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mocks.get,
    put: mocks.put,
    post: mocks.post,
  },
  endpoints: {
    keys: {
      keys: "/accounts/keys/",
    },
    orgPolicy: {
      twoFactor: "/accounts/organization/2fa-policy/",
      affectedKeys: "/accounts/organization/2fa-policy/affected-keys/",
    },
    twoFactor: {
      status: "/accounts/2fa/status/",
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

function renderWithQueryClient(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

describe("OrgTwoFactorPolicySection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockImplementation((url) => {
      if (url === "/accounts/organization/2fa-policy/") {
        return Promise.resolve({
          data: {
            require_2fa: true,
            require_2fa_grace_period_days: 14,
            require_2fa_enforced_at: "2026-06-01T00:00:00Z",
          },
        });
      }
      if (url === "/accounts/2fa/status/") {
        return Promise.resolve({
          data: {
            two_factor_enabled: true,
            methods: {
              totp: { enabled: true, confirmed_at: "2026-06-01T00:00:00Z" },
              passkey: { enabled: false, count: 0 },
            },
            recovery_codes_remaining: 10,
          },
        });
      }
      if (url === "/accounts/organization/2fa-policy/affected-keys/") {
        return Promise.resolve({
          data: {
            require_2fa: true,
            status: "grace",
            grace_ends_at: "2026-06-15T00:00:00Z",
            keys: [],
            machine_keys: [],
            system_key_reads: [],
            has_active_system_key: false,
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    mocks.put.mockResolvedValue({
      data: {
        require_2fa: true,
        require_2fa_grace_period_days: 30,
        require_2fa_enforced_at: "2026-06-01T00:00:00Z",
      },
    });
    mocks.post.mockResolvedValue({
      data: {
        status: "success",
        data: {
          id: "new-system-key-id",
          api_key: "new-api-key-value",
          secret_key: "new-secret-key-value",
          previous_key_id: "old-system-key-id",
          rotated_at: "2026-06-20T00:00:00Z",
        },
      },
    });
  });

  // Org Settings: each heading ran straight into its description
  // ("Organization SecurityConfigure security policies ..."), because both
  // rendered as inline spans. Each is its own block, as in the other Settings
  // sections, so they read as two lines on screen and to a screen reader.
  it.each([
    [
      "Organization Security",
      "Configure security policies for all members of your organization.",
    ],
    [
      "Require 2FA for all members",
      "When enabled, all organization members must set up two-factor authentication.",
    ],
  ])("shows %s and its description as separate lines", async (title, line) => {
    renderWithQueryClient(
      <OrgTwoFactorPolicySection onStatusChange={mocks.onStatusChange} />,
    );

    const heading = await screen.findByText(title);
    const description = screen.getByText(line);

    expect(heading.tagName).toBe("DIV");
    expect(description.tagName).toBe("DIV");
    expect(heading.contains(description)).toBe(false);
    expect(description.contains(heading)).toBe(false);
  });

  it("clamps grace period updates to the API contract maximum", async () => {
    renderWithQueryClient(
      <OrgTwoFactorPolicySection onStatusChange={mocks.onStatusChange} />,
    );

    const input = await screen.findByRole("spinbutton");
    expect(input).toHaveAttribute("max", "30");

    fireEvent.change(input, { target: { value: "90" } });
    fireEvent.click(await screen.findByRole("button", { name: /save/i }));

    await waitFor(() => {
      expect(mocks.put).toHaveBeenCalledWith(
        "/accounts/organization/2fa-policy/",
        {
          require_2fa: true,
          require_2fa_grace_period_days: 30,
        },
      );
    });
  });

  it("hides the machine-key enforcement review while in grace period", async () => {
    renderWithQueryClient(
      <OrgTwoFactorPolicySection onStatusChange={mocks.onStatusChange} />,
    );

    await screen.findByText("Organization Security");
    expect(
      screen.queryByText(/machine keys & system key rotation/i),
    ).not.toBeInTheDocument();
  });

  it("lists machine keys and non-2FA system-key reads when enforced and rotates the system key", async () => {
    let rotated = false;
    mocks.get.mockImplementation((url) => {
      if (url === "/accounts/organization/2fa-policy/") {
        return Promise.resolve({
          data: {
            require_2fa: true,
            require_2fa_grace_period_days: 7,
            require_2fa_enforced_at: "2026-05-01T00:00:00Z",
          },
        });
      }
      if (url === "/accounts/2fa/status/") {
        return Promise.resolve({
          data: {
            two_factor_enabled: true,
            methods: {
              totp: { enabled: true, confirmed_at: "2026-05-01T00:00:00Z" },
              passkey: { enabled: false, count: 0 },
            },
            recovery_codes_remaining: 10,
          },
        });
      }
      if (url === "/accounts/organization/2fa-policy/affected-keys/") {
        return Promise.resolve({
          data: rotated
            ? {
                require_2fa: true,
                status: "enforced",
                grace_ends_at: "2026-05-08T00:00:00Z",
                keys: [],
                machine_keys: [],
                system_key_reads: [],
                has_active_system_key: true,
              }
            : {
                require_2fa: true,
                status: "enforced",
                grace_ends_at: "2026-05-08T00:00:00Z",
                keys: [],
                machine_keys: [
                  {
                    id: "old-system-key-id",
                    name: "system_org_key",
                    type: "system",
                    api_key: "abcd****1234",
                    workspace_id: null,
                    workspace_name: null,
                    created_at: "2026-04-01T00:00:00Z",
                    expires_at: null,
                    minted_by_id: "user-1",
                    minted_by_name: "Alex Admin",
                    minted_by_email: "alex@example.invalid",
                    reason: "minted_without_2fa",
                    can_rotate: true,
                  },
                  {
                    id: "coding-key-id",
                    name: "Agent fix key",
                    type: "coding_agent",
                    api_key: "efgh****5678",
                    workspace_id: null,
                    workspace_name: null,
                    created_at: "2026-04-02T00:00:00Z",
                    expires_at: null,
                    minted_by_id: "user-2",
                    minted_by_name: "Sam Builder",
                    minted_by_email: "sam@example.invalid",
                    reason: "minted_without_2fa",
                    can_rotate: false,
                  },
                ],
                system_key_reads: [
                  {
                    id: "read-1",
                    key_id: "old-system-key-id",
                    api_key: "abcd****1234",
                    read_at: "2026-04-10T12:00:00Z",
                    user_id: "user-1",
                    user_name: "Alex Admin",
                    user_email: "alex@example.invalid",
                  },
                ],
                has_active_system_key: true,
              },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    mocks.post.mockImplementation(() => {
      rotated = true;
      return Promise.resolve({
        data: {
          status: "success",
          data: {
            id: "new-system-key-id",
            api_key: "new-api-key-value",
            secret_key: "new-secret-key-value",
            previous_key_id: "old-system-key-id",
            rotated_at: "2026-06-20T00:00:00Z",
          },
        },
      });
    });

    renderWithQueryClient(
      <OrgTwoFactorPolicySection onStatusChange={mocks.onStatusChange} />,
    );

    expect(
      await screen.findByText(/machine keys & system key rotation/i),
    ).toBeInTheDocument();
    expect(screen.getByText("system_org_key")).toBeInTheDocument();
    expect(screen.getByText("Agent fix key")).toBeInTheDocument();
    expect(
      screen.getByText(/Alex Admin \(alex@example\.invalid\)/),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /rotate system key/i }),
    );

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith("/accounts/keys/", {});
    });
    expect(
      await screen.findByText(/new-api-key-value/),
    ).toBeInTheDocument();
    expect(screen.getByText(/new-secret-key-value/)).toBeInTheDocument();
    // Session replay keeps only an empty box for the new key pair.
    for (const value of [/new-api-key-value/, /new-secret-key-value/]) {
      expect(
        screen.getByText(value).closest("[data-sentry-block].ph-no-capture"),
      ).not.toBeNull();
    }
    await waitFor(() => {
      expect(screen.queryByText("system_org_key")).not.toBeInTheDocument();
    });
  });
});
