import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import KeyDetailDrawer from "./KeyDetailDrawer";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "signed-in-user" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    isReady: true,
    currentOrganizationId: "org-a",
  }),
}));

const { axiosGet, keyState } = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  keyState: { data: null },
}));

vi.mock("./hooks/useApiKeys", () => ({
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({
    data: keyState.data,
    error: null,
    isError: false,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: axiosGet } };
});

vi.mock("react-apexcharts", () => ({
  default: () => <div data-testid="usage-chart" />,
}));

const T0 = new Date(2026, 10, 22, 10, 0, 0).getTime();
// A request lands 30 s after the drawer opened.
const CALL_AT = T0 + 30 * 1000;

const renderDrawer = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <KeyDetailDrawer
        keyId="key-uuid"
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
      />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(T0);
  keyState.data = {
    id: "key-uuid",
    name: "prod key",
    status: "active",
    gatewayKeyId: "gw-key-7f3a",
    allowedModels: [],
    allowedProviders: [],
  };
  // The count includes the new call only when the window ends after it.
  axiosGet.mockImplementation(async (url, { params } = {}) => {
    const count = new Date(params.end).getTime() > CALL_AT ? 6 : 5;
    if (String(url).includes("overview")) {
      return { data: { result: { total_requests: count } } };
    }
    return { data: { result: { series: [] } } };
  });
});
afterEach(() => {
  vi.useRealTimers();
  axiosGet.mockReset();
});

describe("KeyDetailDrawer usage refresh", () => {
  it("shows the new request count and a freshness note after Refresh", async () => {
    renderDrawer();
    const requests = () =>
      screen.getByText("Requests", { selector: "*" }).parentElement;
    await waitFor(() => expect(requests()).toHaveTextContent("5"));

    vi.setSystemTime(T0 + 60 * 1000);
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(requests()).toHaveTextContent("6"));
    expect(screen.getByText(/Updated \d+ s ago/)).toBeInTheDocument();
  });
});
