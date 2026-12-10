/* eslint-disable react/prop-types */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import client from "src/utils/axios";
import VoiceDetailDrawerV2 from "../VoiceDetailDrawerV2";

// Actions -> Add tags on an Observe call. The voice-call payload carries no
// trace tags, and the tags PATCH replaces the trace's whole list, so the
// popover must merge into the project-scoped trace detail and must not save
// before that list is known. Requests go through the real axios client into
// a recording adapter.

const { snackbar, traceDetail } = vi.hoisted(() => ({
  snackbar: vi.fn(),
  traceDetail: { current: { data: undefined, isFetching: true } },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snackbar,
}));
vi.mock("src/utils/PostHog/posthog", () => ({ resetPostHogUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn(), warn: vi.fn() },
}));
vi.mock("src/config-global", () => ({ HOST_API: "https://offline.invalid" }));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: vi.fn(),
  clearTokens: vi.fn(),
  getIsRefreshing: vi.fn(),
  getRefreshToken: vi.fn(),
  getRememberMe: vi.fn(),
  processQueue: vi.fn(),
  refreshTokenRequest: vi.fn(),
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => traceDetail.current,
}));
vi.mock("src/components/traceDetail/DrawerToolbar", () => ({
  default: () => <div data-testid="drawer-toolbar" />,
}));
vi.mock("../VoiceLeftPanel", () => ({
  default: () => <div data-testid="voice-left-panel" />,
}));
vi.mock("../VoiceRightPanel", () => ({
  default: ({ onAction }) => (
    <button type="button" onClick={() => onAction("tags")}>
      Open tags action
    </button>
  ),
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({ default: () => null }),
);
vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/components/imagine/useImagineStore", () => ({
  default: { getState: () => ({ reset: vi.fn() }) },
}));

const TRACE_ID = "00000000-0000-4000-8000-000000000001";

// An Observe voice-call response: no `tags` field.
const observeCall = {
  module: "project",
  id: TRACE_ID,
  trace_id: TRACE_ID,
  project_id: "project-1",
  status: "completed",
};

const adapter = vi.fn();
const originalAdapter = client.defaults.adapter;

beforeEach(() => {
  snackbar.mockReset();
  adapter.mockReset();
  adapter.mockImplementation(async (config) => ({
    status: 200,
    statusText: "OK",
    headers: {},
    config,
    data: {
      status: true,
      result: config.data ? JSON.parse(config.data) : {},
    },
  }));
  client.defaults.adapter = adapter;
});

afterEach(() => {
  client.defaults.adapter = originalAdapter;
});

const tagRequests = () =>
  adapter.mock.calls
    .map(([config]) => config)
    .filter((config) => config.url.includes("/tags/"))
    .map((config) => ({
      method: config.method,
      url: config.url,
      body: JSON.parse(config.data),
    }));

const renderDrawer = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <VoiceDetailDrawerV2 data={observeCall} onClose={vi.fn()} />
    </QueryClientProvider>,
  );
};

describe("VoiceDetailDrawerV2 Actions -> Add tags", () => {
  it("does not save while the call's trace tags are unknown", async () => {
    traceDetail.current = { data: undefined, isFetching: true };
    const user = userEvent.setup();
    renderDrawer();

    await user.click(screen.getByRole("button", { name: "Open tags action" }));

    expect(screen.getByPlaceholderText("Add tag...")).toBeDisabled();
    expect(tagRequests()).toEqual([]);
  });

  it("adds to the call's trace tags instead of replacing them", async () => {
    traceDetail.current = {
      data: { trace: { tags: ["prod"] } },
      isFetching: false,
    };
    const user = userEvent.setup();
    renderDrawer();

    await user.click(screen.getByRole("button", { name: "Open tags action" }));
    await user.type(screen.getByPlaceholderText("Add tag..."), "vip{Enter}");

    await waitFor(() =>
      expect(tagRequests()).toEqual([
        {
          method: "patch",
          url: `/tracer/trace/${TRACE_ID}/tags/`,
          body: { tags: ["prod", "vip"], project_id: "project-1" },
        },
      ]),
    );
  });
});
