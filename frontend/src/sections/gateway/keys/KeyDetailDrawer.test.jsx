import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

const chart = vi.hoisted(() => ({ props: null }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chart.props = props;
    return <div data-testid="usage-chart" />;
  },
}));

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
  keyState.ids = [];
  keyState.refetch.mockReset();
  keyState.create.mockReset();
});

describe("KeyDetailDrawer read recovery", () => {
  it.each([
    ["network", new Error("Network Error")],
    ["server", { statusCode: 500 }],
    ["axios server", { response: { status: 500 } }],
  ])(
    "retries a %s failure without claiming deletion or creating another key",
    async (_, error) => {
      keyState.data = undefined;
      keyState.error = error;
      const user = userEvent.setup();
      const view = renderDrawer();
      expect(screen.getByText("Could not load this key")).toBeVisible();
      expect(screen.queryByText(/not found|deleted/i)).toBeNull();
      await user.click(screen.getByRole("button", { name: "Try again" }));
      expect(keyState.refetch).toHaveBeenCalledTimes(1);
      keyState.error = null;
      keyState.data = {
        id: "key-uuid",
        name: "Same key",
        status: "active",
        gatewayKeyId: "same-gateway-key",
      };
      view.rerender(
        <KeyDetailDrawer
          keyId="key-uuid"
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
        />,
      );
      expect(screen.getByText("Same key")).toBeVisible();
      expect(screen.getByRole("button", { name: "Edit" })).toBeVisible();
      expect(new Set(keyState.ids)).toEqual(new Set(["key-uuid"]));
      expect(keyState.create).not.toHaveBeenCalled();
    },
  );

  it.each([{ statusCode: 404 }, { response: { status: 404 } }, null])(
    "reserves not-found copy for a confirmed missing record: %j",
    (error) => {
      keyState.data = null;
      keyState.error = error;
      renderDrawer();
      expect(screen.getByText(/This key was not found/)).toBeVisible();
      expect(screen.queryByText("Could not load this key")).toBeNull();
      expect(keyState.create).not.toHaveBeenCalled();
    },
  );

  it("keeps pending reads distinct from missing keys", () => {
    keyState.data = null;
    keyState.isLoading = true;
    renderDrawer();
    expect(screen.getByText("Loading key")).toBeVisible();
    expect(screen.queryByText(/not found|deleted/i)).toBeNull();
  });

  it("does not leave stale destructive actions available after a failed refetch", () => {
    keyState.data = { id: "key-uuid", name: "Stale key", status: "active" };
    keyState.error = { statusCode: 500 };
    keyState.isFetching = true;
    renderDrawer();
    expect(screen.getByText("Could not load this key")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Trying again…" }),
    ).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
    expect(screen.queryByText(/not found|deleted/i)).toBeNull();
  });
});

describe("KeyDetailDrawer per-key analytics", () => {
  beforeEach(() => {
    overviewCalls.length = 0;
    usageCalls.length = 0;
    analyticsState.isError = false;
    analyticsState.overview = undefined;
    keyState.data = {
      id: "0f1b1f3e-0000-4000-8000-000000000001",
      name: "prod key",
      status: "active",
      // What the gateway stamps on a request log. Not a UUID, and the only
      // value `api_key_id` can be filtered on.
      gatewayKeyId: "gw-key-7f3a",
      allowedModels: [],
      allowedProviders: [],
    };
  });

  it.each(["isLoading", "isPending", "isPlaceholderData"])(
    "R3-KEYS-ONBOARDING-06 never attributes previous usage to a new key during %s",
    (flag) => {
      analyticsState.overview = {
        total_requests: { value: 1234 },
        total_tokens: { value: 5678 },
      };
      analyticsState.usage = {
        series: [{ bucket: "2026-01-01T00:00:00Z", request_count: 1234 }],
      };
      const view = renderDrawer();
      expect(screen.getByTestId("usage-chart")).toBeInTheDocument();
      keyState.data = {
        ...keyState.data,
        id: "key-b",
        name: "Other key",
        gatewayKeyId: "gw-key-b",
      };
      analyticsState.queryState = { [flag]: true };
      view.rerender(
        <KeyDetailDrawer
          keyId="key-b"
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
        />,
      );
      expect(screen.getByText("Other key")).toBeInTheDocument();
      for (const label of ["Requests", "Cost", "Tokens", "Error rate"]) {
        expect(
          screen
            .getByText(label, { selector: "dt" })
            .parentElement.querySelector('[aria-label="Loading…"]'),
        ).not.toBeNull();
      }
      expect(screen.queryByTestId("usage-chart")).toBeNull();
      for (const calls of [overviewCalls, usageCalls]) {
        expect(calls.at(-1).params.apiKeyId).toBe("gw-key-b");
        expect(calls.at(-1).options).toHaveProperty(
          "placeholderData",
          undefined,
        );
      }
    },
  );

  it("R3-KEYS-ONBOARDING-06 shows pending rather than zero on the initial analytics read", () => {
    analyticsState.queryState = { isPending: true };
    renderDrawer();
    expect(
      screen
        .getByText("Requests", { selector: "dt" })
        .parentElement.querySelector('[aria-label="Loading…"]'),
    ).not.toBeNull();
    expect(screen.queryByTestId("usage-chart")).toBeNull();
  });

  it("filters by the gateway key id, not the key's UUID primary key", () => {
    renderDrawer();

    expect(overviewCalls.at(-1).params.apiKeyId).toBe("gw-key-7f3a");
    expect(usageCalls.at(-1).params.apiKeyId).toBe("gw-key-7f3a");
  });

  // Analytics picks each range's bucket size from one table
  // (analytics/analyticsRange.js: 6H by the minute, 24H and 7D by the hour,
  // 30D by the day). The drawer has one range, the last 7 days, and asks for
  // that range's buckets from the same table, not a fixed "1h" bucket of its
  // own.
  it("asks for the 7-day range's buckets the way Analytics does", () => {
    renderDrawer();

    const { params } = usageCalls.at(-1);
    expect(ANALYTICS_GRANULARITIES).toContain(params.granularity);
    expect(params.granularity).toBe(rangeWindow("7d").granularity);
    expect(params.granularity).toBe("hour");
    expect(Date.parse(params.end) - Date.parse(params.start)).toBe(
      7 * 24 * 60 * 60 * 1000,
    );
    expect(overviewCalls.at(-1).params).toMatchObject({
      start: params.start,
      end: params.end,
    });
  });

  it("opens Logs filtered to this key, on the parameter Logs reads", () => {
    // Logs (logs/hooks/useFilters.js) and the API read api_key_id; an
    // api_key parameter is refused by the dev contract and ignored by the
    // API, which then lists every request of the organization.
    renderDrawer();
    const link = screen.getByRole("link", { name: /view logs/i });
    expect(link.getAttribute("href")).toBe(
      "/dashboard/gateway/logs?api_key_id=gw-key-7f3a",
    );
  });

  it("keeps these ambient reads off the app-wide error toast", () => {
    // Otherwise a failed refetch lands next to a save the user just made and
    // reads as "the save failed".
    renderDrawer();

    expect(overviewCalls.at(-1).options.meta).toEqual({ errorHandled: true });
    expect(usageCalls.at(-1).options.meta).toEqual({ errorHandled: true });
  });

  it("asks for hourly buckets in a value the analytics API accepts", () => {
    // The API knows minute, hour, day, week and month; anything else is
    // silently served as hourly.
    renderDrawer();

    expect(usageCalls.at(-1).params.granularity).toBe("hour");
  });

  it("reports a failed usage read in the panel it belongs to", () => {
    analyticsState.isError = true;

    renderDrawer();

    expect(
      screen.getByText(/Usage for this key could not be loaded/i),
    ).toBeInTheDocument();
  });

  // A key that sent nothing has a true 0 requests, cost
  // and tokens, but no error rate; it read "0.0%" (and "0%" when missing).
  it("reads — for the error rate of a key with no requests", () => {
    analyticsState.overview = {
      total_requests: { value: 0, trend: null },
      total_cost: { value: "0", trend: null },
      total_tokens: { value: 0, trend: null },
      error_rate: { value: 0, trend: null },
    };

    renderDrawer();

    const figure = (label) =>
      screen.getByText(label, { selector: "dt" }).parentElement.textContent;
    expect(figure("Requests")).toBe("Requests0");
    expect(figure("Cost")).toBe("Cost$0.00");
    expect(figure("Tokens")).toBe("Tokens0");
    expect(figure("Error rate")).toBe("Error rate\u2014");
  });

  it("shows a dash, never a zero, for each figure the failed read did not give", () => {
    // Under its own "could not be loaded" line the panel read Requests 0,
    // Cost $0.00, Tokens 0, Error rate 0%.
    analyticsState.isError = true;

    renderDrawer();

    const figure = (label) =>
      screen.getByText(label, { selector: "dt" }).parentElement.textContent;
    expect(figure("Requests")).toBe("Requests\u2014");
    expect(figure("Cost")).toBe("Cost\u2014");
    expect(figure("Tokens")).toBe("Tokens\u2014");
    expect(figure("Error rate")).toBe("Error rate\u2014");
  });

  // A key's Cost over unpriced requests (stored at 0) read
  // "$0.00". It reads unknown when none had a price, a floor when some had.
  it("reads the key's Cost as unknown or a floor when its requests had no price", () => {
    const figure = (label) =>
      screen.getByText(label, { selector: "dt" }).parentElement;
    analyticsState.overview = {
      total_requests: { value: 4, trend: null },
      total_cost: { value: "0", trend: null, unpriced_requests: 4 },
      total_tokens: { value: 3208, trend: null },
      error_rate: { value: 0, trend: null },
    };
    const { unmount } = renderDrawer();
    expect(figure("Cost").textContent).toBe("Cost\u2014");
    expect(within(figure("Cost")).getByTitle("No price found")).toBeVisible();
    unmount();

    analyticsState.overview = {
      ...analyticsState.overview,
      total_cost: { value: "0.02", trend: null, unpriced_requests: 1 },
    };
    renderDrawer();
    expect(figure("Cost").textContent).toBe("Cost\u2265\u00a0$0.02");
    expect(
      within(figure("Cost")).getByTitle(
        "1 of 4 requests had no price found, so this total counts only the priced ones.",
      ),
    ).toBeVisible();
  });

  it("says nothing when the usage read succeeded", () => {
    renderDrawer();

    expect(
      screen.queryByText(/Usage for this key could not be loaded/i),
    ).not.toBeInTheDocument();
  });
});

describe("KeyDetailDrawer actions", () => {
  beforeEach(() => {
    org.level = 8;
    keyState.data = {
      id: "key-uuid",
      user: "peer-user",
      organization: "org-a",
      name: "prod key",
      status: "active",
      gatewayKeyId: "gw-key-7f3a",
      keyPrefix: "sk-agentcc-4...",
      allowedModels: ["gpt-4o"],
      allowedProviders: [],
    };
  });

  it("hands Edit, Rotate and Revoke of its own live key to the page, for a writer", async () => {
    keyState.data.user = "signed-in-user";
    const onRotate = vi.fn();
    const onRevoke = vi.fn();
    render(
      <KeyDetailDrawer
        keyId="key-uuid"
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        onEdit={vi.fn()}
        onRotate={onRotate}
        onRevoke={onRevoke}
      />,
    );
    screen.getByRole("button", { name: "Rotate key" }).click();
    screen.getByRole("button", { name: "Revoke" }).click();
    expect(onRotate).toHaveBeenCalledWith(keyState.data);
    expect(onRevoke).toHaveBeenCalledWith(keyState.data);
    expect(screen.getByText("All providers")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();
  });

  it("offers no actions on a revoked key", () => {
    keyState.data = { ...keyState.data, status: "revoked" };
    render(<KeyDetailDrawer keyId="key-uuid" open onClose={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Rotate key" })).toBeNull();
    expect(screen.getByText("Revoked")).toBeInTheDocument();
    expect(
      screen.getByText(/Gateway enforcement is not confirmed/),
    ).toBeInTheDocument();
  });

  it("hides peer Rotate and shows a reader Edit and Revoke disabled, saying why", () => {
    org.level = 3;
    render(<KeyDetailDrawer keyId="key-uuid" open onClose={vi.fn()} />);
    for (const name of ["Edit", "Revoke"]) {
      expectAdminOnly(screen.getByRole("button", { name }));
    }
    expect(screen.queryByRole("button", { name: "Rotate key" })).toBeNull();
    expect(screen.getByRole("link", { name: /View logs/i })).toBeEnabled();
  });
});

describe("KeyDetailDrawer allowed IP addresses", () => {
  const show = (fields) => {
    keyState.data = {
      id: "key-uuid",
      name: "Limited key",
      status: "active",
      gatewayKeyId: "limited-gateway-key",
      ...fields,
    };
    renderDrawer();
    return screen
      .queryByRole("heading", { name: "Allowed IP addresses" })
      ?.closest("section");
  };

  it("lists the addresses the gateway applies, not the metadata's old copy", () => {
    const section = show({
      allowedIps: ["203.0.113.0/24", "2001:db8::1"],
      metadata: { allowed_ips: "10.0.0.0/8" },
    });
    expect(within(section).getByText("203.0.113.0/24")).toBeVisible();
    expect(within(section).getByText("2001:db8::1")).toBeVisible();
    expect(screen.queryByText("10.0.0.0/8")).toBeNull();
  });

  it("says a key without a limit works from any address", () => {
    const section = show({ allowedIps: [] });
    expect(within(section).getByText("Any address")).toBeVisible();
  });

  it("does not claim any address when the reply left the limit out", () => {
    expect(show({ allowedIps: null })).toBeUndefined();
    expect(screen.queryByText("Any address")).toBeNull();
  });
});

describe("KeyDetailDrawer request history", () => {
  it("draws a key's only bucket as a dot", () => {
    keyState.data = { id: "key-uuid", gatewayKeyId: "gk-1", status: "active" };
    analyticsState.overview = { total_requests: { value: 3 } };
    analyticsState.usage = {
      series: [{ bucket: "2026-12-30T08:00:00Z", request_count: 3 }],
    };
    renderDrawer();
    expect(chart.props.options.markers.discrete).toEqual([
      expect.objectContaining({ seriesIndex: 0, dataPointIndex: 0 }),
    ]);
  });
});
