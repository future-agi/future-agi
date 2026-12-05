import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import client from "src/utils/axios";
import CallDetailsBar from "src/components/VoiceDetailDrawerV2/CallDetailsBar";
import ChatDetailsBar from "src/components/ChatDetailDrawerV2/ChatDetailsBar";
import SpanDetailPane from "../SpanDetailPane";

// The inline tag rows on the call drawer, the chat drawer and the span pane's
// trace branch PATCH /tracer/trace/{id}/tags/, which only accepts tag names.
// Requests go through the real axios client (and its OpenAPI request guard)
// into a recording adapter.

const { snackbar } = vi.hoisted(() => ({ snackbar: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: snackbar,
}));
vi.mock("src/utils/PostHog/posthog", () => ({ resetPostHogUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn() },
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
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
// What the trace-detail read returns; Observe rows read their tags from it.
const traceDetail = vi.hoisted(() => ({ current: { data: null } }));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => traceDetail.current,
}));
vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: () => <div data-testid="scores-list" />,
}));

const TRACE_ID = "00000000-0000-4000-8000-000000000001";
const TAGS_URL = `/tracer/trace/${TRACE_ID}/tags/`;

const adapter = vi.fn();
const originalAdapter = client.defaults.adapter;

beforeEach(() => {
  traceDetail.current = { data: null };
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
    .filter((config) => config.url.includes("tags"))
    .map((config) => ({
      method: config.method,
      url: config.url,
      body: JSON.parse(config.data),
    }));

const renderWithClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

const addInlineTag = async (name) => {
  const user = userEvent.setup();
  await user.click(screen.getByText("tag"));
  await user.type(screen.getByPlaceholderText("tag name"), `${name}{Enter}`);
};

// TagChip renders the name inside the chip box next to its remove button.
const removeInlineTag = async (name) => {
  const user = userEvent.setup();
  const chip = screen.getByText(name).parentElement;
  await user.click(chip.querySelector("button"));
};

const expectTagPatch = async (tags, scope = {}) => {
  await waitFor(() =>
    expect(tagRequests()).toEqual([
      { method: "patch", url: TAGS_URL, body: { tags, ...scope } },
    ]),
  );
  expect(snackbar).not.toHaveBeenCalledWith(
    "Failed to update tags",
    expect.anything(),
  );
};

const sites = [
  {
    name: "call drawer (CallDetailsBar)",
    render: (tags) =>
      renderWithClient(
        <CallDetailsBar
          data={{
            trace_id: TRACE_ID,
            module: "simulate",
            status: "completed",
            tags,
          }}
        />,
      ),
  },
  {
    name: "chat drawer (ChatDetailsBar)",
    render: (tags) =>
      renderWithClient(
        <ChatDetailsBar
          data={{
            trace_id: TRACE_ID,
            module: "simulate",
            status: "completed",
            tags,
          }}
        />,
      ),
  },
  {
    // Without a span id the pane's tag row writes to the trace instead.
    name: "span pane trace branch (SpanDetailPane)",
    // The pane's project scopes the trace write.
    scope: { project_id: "project-1" },
    render: (tags) =>
      renderWithClient(
        <SpanDetailPane
          entry={{ observation_span: { trace: TRACE_ID, name: "root", tags } }}
          projectId="project-1"
          onClose={() => {}}
        />,
      ),
  },
];

describe.each(sites)(
  "$name inline trace tags",
  ({ render: renderSite, scope }) => {
    it("adds a tag with a string-only payload", async () => {
      renderSite([{ name: "prod", color: "#3B82F6" }]);

      await addInlineTag("need improvement");

      await expectTagPatch(["prod", "need improvement"], scope);
    });

    it("removes a tag with a string-only payload", async () => {
      renderSite(["prod", { name: "vip", color: "#EF4444" }]);

      await removeInlineTag("prod");

      await expectTagPatch(["vip"], scope);
    });
  },
);

// Observe call and chat payloads carry no trace tags; the rows read them from
// the project-scoped trace detail, and must not save before that list is
// known (a save replaces the whole list).
describe.each([
  ["call drawer (CallDetailsBar)", CallDetailsBar],
  ["chat drawer (ChatDetailsBar)", ChatDetailsBar],
])("%s Observe inline trace tags", (_name, Bar) => {
  const observeCall = {
    trace_id: TRACE_ID,
    project_id: "project-1",
    module: "project",
    status: "completed",
  };

  it("offers no tag edits while the trace's tags are unknown", () => {
    traceDetail.current = { data: undefined, isFetching: true };
    renderWithClient(<Bar data={observeCall} />);

    expect(screen.queryByText("tag")).toBeNull();
  });

  it("merges into the trace's tags and scopes the write to its project", async () => {
    traceDetail.current = { data: { trace: { tags: ["prod"] } } };
    renderWithClient(<Bar data={observeCall} />);

    await addInlineTag("vip");

    await expectTagPatch(["prod", "vip"], { project_id: "project-1" });
  });
});
