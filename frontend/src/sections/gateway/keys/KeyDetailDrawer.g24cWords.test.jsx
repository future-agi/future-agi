import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  within,
  fireEvent,
  waitFor,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import KeyDetailDrawer from "./KeyDetailDrawer";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: org.level,
    isReady: true,
    currentOrganizationId: "org-a",
  }),
}));

const { keyState, analyticsState, overviewCalls, usageCalls } = vi.hoisted(
  () => ({
    keyState: {
      data: null,
      error: null,
      isLoading: false,
      isFetching: false,
      refetch: vi.fn(),
      ids: [],
      create: vi.fn(),
    },
    analyticsState: { isError: false, overview: undefined },
    overviewCalls: [],
    usageCalls: [],
  }),
);

vi.mock("./hooks/useApiKeys", () => ({
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: (id) => {
    keyState.ids.push(id);
    return { ...keyState, isError: Boolean(keyState.error) };
  },
  useCreateApiKey: () => ({ mutate: keyState.create }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null,
  }),
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: (params, options) => {
    overviewCalls.push({ params, options });
    return {
      data: analyticsState.overview,
      isError: analyticsState.isError,
      ...analyticsState.queryState,
    };
  },
}));

vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: (params, options) => {
    usageCalls.push({ params, options });
    return {
      data: analyticsState.usage,
      isError: analyticsState.isError,
      ...analyticsState.queryState,
    };
  },
}));

vi.mock("react-apexcharts", () => ({
  default: () => <div data-testid="usage-chart" />,
}));

const writeText = vi.fn();

const renderDrawer = () =>
  render(
    <KeyDetailDrawer
      keyId="key-uuid"
      open
      onClose={vi.fn()}
      gatewayId="gw-1"
    />,
  );

beforeEach(() => {
  analyticsState.queryState = {};
  analyticsState.usage = undefined;
  keyState.error = null;
  keyState.isLoading = false;
  keyState.isFetching = false;
  writeText.mockReset();
  writeText.mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  keyState.data = {
    id: "key-uuid",
    name: "prod key",
    status: "active",
    gatewayKeyId: "gk-2",
    allowedModels: [],
    allowedProviders: [],
  };
});

describe("KeyDetailDrawer g24c: raw ids are not content (A6)", () => {
  it("does not print the key id or a Key ID row", () => {
    renderDrawer();
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toContain("gk-2");
    expect(within(dialog).queryByText("Key ID")).not.toBeInTheDocument();
  });

  it("offers Copy reference, which copies the id", async () => {
    renderDrawer();
    fireEvent.click(screen.getByRole("button", { name: "Copy reference" }));
    expect(writeText).toHaveBeenCalledWith("gk-2");
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Reference copied", {
        variant: "success",
      }),
    );
  });
});
