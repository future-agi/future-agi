import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "src/utils/test-utils";
import CacheStatusView from "../CacheStatusView";
import { useAnalyticsOverview } from "../../analytics/hooks/useAnalyticsOverview";

// The savings cost the server one more look through the week's requests, so the
// Cache page asks for them, in a read of its own, and no other page does.

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: { gateway: { analyticsOverview: "/agentcc/analytics/overview/" } },
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../settings/OrgConfigEditor", () => ({ default: () => null }));

const wrapper = ({ children }) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {children}
  </QueryClientProvider>
);
const figure = (label) => screen.getByText(label).parentElement.textContent;
const FIGURES = {
  total_requests: { value: 26 },
  cache_hit_rate: { value: 76.92 },
};
const answer = (result) => ({ data: { result } });
const show = () =>
  render(<CacheStatusView config={{ cache: { enabled: true } }} />, {
    wrapper,
  });

beforeEach(() => {
  get.mockReset();
  get.mockImplementation(async (_, { params }) =>
    answer({
      ...FIGURES,
      ...(params.cache_savings && {
        cache_savings: { value: "0.002000", hits: 20, uncounted_hits: 0 },
      }),
    }),
  );
});

it("asks for the savings and shows them", async () => {
  show();
  await waitFor(() =>
    expect(figure("Est. savings")).toBe("Est. savings$0.0020"),
  );
  expect(get.mock.calls.map(([, { params }]) => params.cache_savings)).toEqual([
    undefined,
    true,
  ]);
});

it("keeps the other figures when the savings take the server too long", async () => {
  get.mockImplementation(async (_, { params }) => {
    if (params.cache_savings) throw { statusCode: 400, code: "query_timeout" };
    return answer(FIGURES);
  });
  show();
  expect(
    await screen.findByText(
      "What the cache saved in the last 7 days could not be worked out.",
      {},
      { timeout: 10000 },
    ),
  ).toBeInTheDocument();
  expect(figure("Est. savings")).toBe("Est. savings\u2014");
  expect(figure("Total requests")).toBe("Total requests26");
  expect(figure("Cache hits")).toBe("Cache hits20");
  expect(screen.queryByText(/could not be loaded/)).toBeNull();
}, 15000);

it.each([
  ["only the savings fail", (params) => params.cache_savings],
  ["both reads fail", () => true],
  ["only the figures fail", (params) => !params.cache_savings],
])(
  "brings all four figures back on Try again when %s",
  async (_, fails) => {
    const healthy = get.getMockImplementation();
    get.mockImplementation(async (url, asked) => {
      if (fails(asked.params)) throw { statusCode: 503 };
      return healthy(url, asked);
    });
    show();
    const again = await screen.findByRole(
      "button",
      { name: "Try again" },
      { timeout: 10000 },
    );
    const labels = [
      "Cache hit rate",
      "Total requests",
      "Cache hits",
      "Est. savings",
    ];
    // No figure stands beside a sentence that says there are none.
    if (fails({}))
      for (const label of labels) expect(figure(label)).toBe(`${label}\u2014`);

    get.mockImplementation(healthy);
    fireEvent.click(again);
    await waitFor(() => expect(figure("Est. savings")).toMatch(/\$0\.0020$/));
    for (const label of labels) expect(figure(label)).not.toMatch(/\u2014$/);
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  },
  15000,
);

it("is not asked for them by another page", async () => {
  const { result } = renderHook(
    () => useAnalyticsOverview({ start: "a", end: "b" }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get.mock.lastCall[1].params).toEqual({ start: "a", end: "b" });
});
