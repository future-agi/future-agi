import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { screen, userEvent, within } from "src/utils/test-utils";

import { renderPage as render } from "../guardrails/__tests__/helpers";
import KeyManagementSection from "./KeyManagementSection";
import { OTHER_PERSON_ROTATE_REASON } from "./secretRotation";

// A gateway key's new secret goes to the person the key belongs to. An
// organization Owner or Admin still edits and revokes another person's key,
// and rotates a key that belongs to no one.
const state = vi.hoisted(() => ({ keys: [] }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 15,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => {
  const idle = () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false });
  return {
    useApiKeys: () => ({ data: state.keys, isLoading: false }),
    useApiKeyDetail: (id) => ({
      data: state.keys.find((key) => key.id === id),
      isLoading: false,
    }),
    useApiKeyLimits: () => ({
      data: undefined,
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    }),
    useSyncApiKeys: idle,
    useRevokeApiKey: idle,
    useRotateApiKey: idle,
    useRotateApiKeySecret: idle,
    useUpdateApiKey: idle,
  };
});
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

beforeEach(() => {
  state.keys = [
    ["Peer", "peer-user"],
    ["Own", "signed-in-user"],
    ["Service", null],
  ].map(([name, user]) => ({
    id: `fixture-${name.toLowerCase()}`,
    name: `${name} key`,
    status: "active",
    owner: `${name} owner`,
    user,
    organization: "org-a",
    allowedModels: [],
    allowedProviders: [],
  }));
});

const openMenu = async (name) => {
  await userEvent.click(
    screen.getByRole("button", { name: `Actions for ${name}` }),
  );
  return screen.findByRole("menu");
};

describe("Rotate secret and the person a key belongs to", () => {
  it("shows an admin why another person's key is not rotated here, and still revokes it", async () => {
    render(<KeyManagementSection />);
    const menu = await openMenu("Peer key");

    const rotate = within(menu).getByRole("menuitem", {
      name: "Rotate secret",
    });
    expect(rotate).toHaveAttribute("aria-disabled", "true");
    expect(within(menu).getByText(OTHER_PERSON_ROTATE_REASON)).toBeVisible();
    expect(rotate).toHaveAccessibleDescription(OTHER_PERSON_ROTATE_REASON);

    await userEvent.click(
      within(menu).getByRole("menuitem", { name: "Revoke" }),
    );
    expect(await screen.findByText(/^Revoke .*Peer key.*\?$/)).toBeVisible();
  });

  it.each(["Own key", "Service key"])(
    "lets an admin rotate the secret of %s",
    async (name) => {
      render(<KeyManagementSection />);
      const menu = await openMenu(name);
      expect(
        within(menu).queryByText(OTHER_PERSON_ROTATE_REASON),
      ).not.toBeInTheDocument();

      await userEvent.click(
        within(menu).getByRole("menuitem", { name: "Rotate secret" }),
      );
      expect(await screen.findByTestId("rotate-secret-dialog")).toBeVisible();
    },
  );

  it("says why on the key's page too", async () => {
    render(<KeyManagementSection />);
    await userEvent.click(
      screen.getByRole("button", { name: "View details for Peer key" }),
    );
    const reason = await screen.findByLabelText(OTHER_PERSON_ROTATE_REASON);
    expect(
      within(reason).getByRole("button", { name: "Rotate secret" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Revoke" })).toBeEnabled();
  });
});
