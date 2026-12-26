import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import userEvent from "@testing-library/user-event";
import { act, render, screen } from "src/utils/test-utils";

import ProviderManagementSection from "../../../providers/ProviderManagementSection";
import {
  GATEWAY_ADMIN_NOTICE,
  GATEWAY_ADMIN_ONLY,
} from "../../../constants/gatewayAdmin";
import {
  ADMIN_LEVELS,
  expectAdminOnly,
  expectEditable,
} from "../../../testing/adminOnly";

// The Providers page as a Member or a Viewer: the reason they cannot change
// it is a visible line under the title, and Add provider stays disabled with
// its "Owner or Admin only" name and hover tooltip.

let mockOrgLevel = 3;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({}),
  useNavigate: () => vi.fn(),
}));

vi.mock(
  "ag-grid-react",
  async () => await import("../../../providers/__tests__/grid-mock"),
);

const mutation = () => ({
  mutate: vi.fn(),
  isPending: false,
  isError: false,
  error: null,
});

vi.mock("../../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));

vi.mock("../../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      providers: {
        openai: { base_url: "https://api.openai.com/v1", models: ["gpt-4o"] },
      },
    },
    isLoading: false,
  }),
  useProviderHealth: () => ({ data: { providers: [] }, isLoading: false }),
  useReloadConfig: () => mutation(),
  useRemoveProvider: () => mutation(),
  useUpdateConfig: () => mutation(),
  isSavedButNotApplied: () => false,
  refreshGatewayConfig: vi.fn(),
}));

vi.mock("../../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null, isLoading: false }),
  useCreateOrgConfig: () => mutation(),
}));

vi.mock("../../../providers/AddProviderDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({ credits: null, creditsAvailable: false }),
}));

// The frame loads the notice on demand: wait for it, so a page that shows
// no line has rendered it, not merely not yet.
const renderPage = async () => {
  render(
    <HelmetProvider>
      <ProviderManagementSection />
    </HelmetProvider>,
  );
  await act(async () => {
    await import("../../GatewayAdminNotice");
  });
};

beforeEach(() => {
  mockOrgLevel = 3;
});

describe("Providers page reason line", () => {
  it.each([
    ["a Member", 3],
    ["a Viewer", 1],
  ])(
    "shows %s the reason once while Add provider stays disabled",
    async (_who, level) => {
      mockOrgLevel = level;
      await renderPage();
      expect(screen.getAllByText(GATEWAY_ADMIN_NOTICE)).toHaveLength(1);
      const add = screen.getByRole("button", { name: "Add provider key" });
      expectAdminOnly(add);
      // The hover tooltip is still there for a pointer.
      const user = userEvent.setup();
      await user.hover(add.closest(`[aria-label="${GATEWAY_ADMIN_ONLY}"]`));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        GATEWAY_ADMIN_ONLY,
      );
    },
  );

  it.each(ADMIN_LEVELS)("shows %s no reason line", async (_who, level) => {
    mockOrgLevel = level;
    await renderPage();
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
    expectEditable(screen.getByRole("button", { name: "Add provider key" }));
  });
});
