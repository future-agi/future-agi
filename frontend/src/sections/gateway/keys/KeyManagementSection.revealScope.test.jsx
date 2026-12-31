import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, userEvent } from "src/utils/test-utils";
import { renderPage } from "../guardrails/__tests__/helpers";
import KeyManagementSection from "./KeyManagementSection";

const fixture = vi.hoisted(() => ({
  organizationId: "org-a",
  gatewayId: "gw-a",
  rotateReset: vi.fn(),
  revealSeen: null,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: fixture.organizationId,
    isReady: true,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceRole: "workspace_member",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "actor" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({
  default: ({ onCreated }) => (
    <button
      type="button"
      onClick={() =>
        onCreated({
          id: "key-1",
          name: "Scoped Key",
          secret: "fi-test-one-time-secret",
        })
      }
    >
      Trigger create
    </button>
  ),
}));
vi.mock("./EditKeyDialog", () => ({ default: () => null }));
vi.mock("./KeyDetailDrawer", () => ({
  default: ({ onRotateSecret }) => (
    <button
      type="button"
      onClick={() =>
        onRotateSecret({
          id: "key-1",
          status: "active",
          organization: fixture.organizationId,
        })
      }
    >
      Trigger secret rotation
    </button>
  ),
}));
vi.mock("./RotateSecretDialog", () => ({
  default: () => <div data-testid="rotate-secret-dialog" />,
}));
vi.mock("./OneTimeKeyReveal", () => ({
  default: ({ reveal }) => {
    fixture.revealSeen = reveal;
    return reveal ? (
      <div data-testid="one-time-reveal">{reveal.secret}</div>
    ) : null;
  },
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: fixture.gatewayId }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [], isLoading: false, isError: false }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: null, isLoading: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({
    isPending: false,
    reset: fixture.rotateReset,
    mutate: vi.fn(),
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  fixture.organizationId = "org-a";
  fixture.gatewayId = "gw-a";
  fixture.revealSeen = null;
});

describe("KeyManagementSection one-time reveal scope", () => {
  it("drops the revealed key immediately when the organization or gateway changes", async () => {
    const user = userEvent.setup();
    const { rerender } = renderPage(<KeyManagementSection />);

    await user.click(screen.getByRole("button", { name: "Trigger create" }));
    expect(screen.getByTestId("one-time-reveal").textContent).toBe(
      "fi-test-one-time-secret",
    );

    // Organization switch hides the secret immediately on render.
    fixture.organizationId = "org-b";
    rerender(<KeyManagementSection />);
    expect(screen.queryByTestId("one-time-reveal")).toBeNull();
    expect(fixture.revealSeen).toBeNull();
    expect(fixture.rotateReset).toHaveBeenCalled();

    // Switching back does not resurrect the cleared secret.
    fixture.organizationId = "org-a";
    rerender(<KeyManagementSection />);
    expect(screen.queryByTestId("one-time-reveal")).toBeNull();

    // Gateway switch also clears a newly created secret.
    await user.click(screen.getByRole("button", { name: "Trigger create" }));
    expect(screen.getByTestId("one-time-reveal")).toBeTruthy();

    fixture.gatewayId = "gw-b";
    rerender(<KeyManagementSection />);
    expect(screen.queryByTestId("one-time-reveal")).toBeNull();
  });

  it("clears the revealed key on a cross-tab accessToken storage change", async () => {
    const user = userEvent.setup();
    renderPage(<KeyManagementSection />);

    await user.click(screen.getByRole("button", { name: "Trigger create" }));
    expect(screen.getByTestId("one-time-reveal")).toBeTruthy();

    // Unrelated storage key does not clear the reveal.
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "theme-mode", newValue: "dark" }),
      );
    });
    expect(screen.getByTestId("one-time-reveal")).toBeTruthy();

    // Another tab changing accessToken clears the secret immediately.
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "accessToken",
          newValue: "other-session-token",
        }),
      );
    });
    expect(screen.queryByTestId("one-time-reveal")).toBeNull();
  });

  it("closes a secret rotation, and the secret it shows, with its organization or session", async () => {
    const user = userEvent.setup();
    const { rerender } = renderPage(<KeyManagementSection />);
    const rotate = () =>
      user.click(
        screen.getByRole("button", { name: "Trigger secret rotation" }),
      );

    await rotate();
    expect(screen.getByTestId("rotate-secret-dialog")).toBeTruthy();
    fixture.organizationId = "org-b";
    rerender(<KeyManagementSection />);
    expect(screen.queryByTestId("rotate-secret-dialog")).toBeNull();

    await rotate();
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "accessToken", newValue: null }),
      );
    });
    expect(screen.queryByTestId("rotate-secret-dialog")).toBeNull();
  });
});
