import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";
import CredentialsSinceInviteSection from "../CredentialsSinceInviteSection";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    credentialsSinceInvite: {
      list: () => "/accounts/credentials-since-invite/",
      revoke: () => "/accounts/credentials-since-invite/revoke/",
      revokeAll: () => "/accounts/credentials-since-invite/revoke-all/",
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ITEM = {
  id: "00000000-0000-4000-8000-000000000001",
  kind: "api_key",
  name: "Synthetic deploy key",
  label: "API key",
  created_at: "2026-12-01T10:00:00Z",
};

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

const renderSection = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CredentialsSinceInviteSection />
    </QueryClientProvider>,
  );

describe("CredentialsSinceInviteSection", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.post.mockReset();
    mocks.post.mockResolvedValue({ data: { revoked: 1 } });
    enqueueSnackbar.mockClear();
  });

  it("shows nothing before the password reset", async () => {
    mocks.get.mockResolvedValue({
      data: {
        since: "2026-11-30T10:00:00Z",
        mailbox_confirmed: false,
        items: [ITEM],
      },
    });
    const { container } = renderSection();
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
    await settle();
    expect(container).toBeEmptyDOMElement();
  });

  it("shows nothing when there is nothing to review", async () => {
    mocks.get.mockResolvedValue({
      data: { since: null, mailbox_confirmed: false, items: [] },
    });
    const { container } = renderSection();
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
    await settle();
    expect(container).toBeEmptyDOMElement();
  });

  it("lists each item and revokes all after confirming", async () => {
    mocks.get.mockResolvedValue({
      data: {
        since: "2026-11-30T10:00:00Z",
        mailbox_confirmed: true,
        items: [ITEM],
      },
    });
    renderSection();

    expect(await screen.findByText("Synthetic deploy key")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Revoke all" }));
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/credentials-since-invite/revoke-all/",
        {},
      ),
    );
  });

  it("stays hidden without a toast when the list is refused", async () => {
    mocks.get.mockRejectedValue({
      statusCode: 403,
      code: "saml_scoped_session",
      result: "Sign in with your password or OAuth.",
    });
    const { container } = render(
      <QueryClientProvider
        client={
          new QueryClient({
            queryCache: new QueryCache({ onError: handleError }),
          })
        }
      >
        <CredentialsSinceInviteSection />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(1));
    await settle();
    expect(container).toBeEmptyDOMElement();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("names older MCP tokens apart from MCP app connections", async () => {
    mocks.get.mockResolvedValue({
      data: {
        since: "2026-11-30T10:00:00Z",
        mailbox_confirmed: true,
        items: [
          {
            ...ITEM,
            id: "00000000-0000-4000-8000-000000000002",
            kind: "mcp_grant",
            name: "MCP access token, added 30 Nov 2026, 10:00 UTC",
            label: "MCP access token (older connection)",
          },
        ],
      },
    });
    renderSection();

    expect(
      await screen.findByText("MCP access token (older connection)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Connections made from MCP apps aren't listed here/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/MCP app access/)).not.toBeInTheDocument();
  });

  it("revokes one item from its menu", async () => {
    mocks.get.mockResolvedValue({
      data: {
        since: "2026-11-30T10:00:00Z",
        mailbox_confirmed: true,
        items: [ITEM],
      },
    });
    renderSection();

    fireEvent.click(
      await screen.findByRole("button", {
        name: "Actions for Synthetic deploy key",
      }),
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Revoke" }));
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/credentials-since-invite/revoke/",
        { kind: "api_key", id: ITEM.id },
      ),
    );
  });
});
