import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within, userEvent } from "src/utils/test-utils";
import KeyDetailDrawer from "./KeyDetailDrawer";
import { expectAdminOnly } from "../testing/adminOnly";
import {
  ANALYTICS_GRANULARITIES,
  rangeWindow,
} from "../analytics/analyticsRange";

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

const local = (y, m, d, h, mi, s = 0) =>
  new Date(y, m - 1, d, h, mi, s).toISOString();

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
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 10, 0, 0));
  keyState.data = {
    id: "key-uuid",
    name: "prod key",
    status: "active",
    gatewayKeyId: "gw-key-7f3a",
    allowedModels: [],
    allowedProviders: [],
    created_at: local(2026, 11, 20, 10, 0, 12),
    updated_at: local(2026, 11, 22, 6, 41, 5),
    last_used_at: local(2026, 11, 22, 6, 41, 5),
    expires_at: local(2025, 12, 31, 23, 59, 0),
  };
});
afterEach(() => vi.useRealTimers());

const valueOf = (label) => {
  const row = screen.getByText(label, { selector: "*" }).parentElement;
  return row;
};

describe("KeyDetailDrawer dates", () => {
  it("renders Created, Updated, Last used and Expires as <time> in the ruled format", () => {
    renderDrawer();
    const created = valueOf("Created").querySelector("time");
    expect(created).toHaveTextContent("Nov 20, 10:00 AM");
    expect(created).toHaveAttribute("dateTime", keyState.data.created_at);
    expect(created.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
    expect(valueOf("Updated").querySelector("time")).toHaveTextContent(
      "06:41 AM",
    );
    expect(valueOf("Last used").querySelector("time")).toHaveTextContent(
      "06:41 AM",
    );
    expect(valueOf("Expires").querySelector("time")).toHaveTextContent(
      "Dec 31, 2025, 11:59 PM",
    );
  });

  it("keeps Never for no expiry or use, and shows no raw ISO or zone-suffixed stamp", () => {
    keyState.data = {
      ...keyState.data,
      last_used_at: null,
      expires_at: null,
    };
    renderDrawer();
    expect(valueOf("Expires")).toHaveTextContent("Never");
    expect(valueOf("Expires").querySelector("time")).toBeNull();
    expect(valueOf("Last used")).toHaveTextContent("Never");
    expect(document.body.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
    expect(document.body.textContent).not.toMatch(/\d{2}:\d{2}:\d{2}/);
  });
});
