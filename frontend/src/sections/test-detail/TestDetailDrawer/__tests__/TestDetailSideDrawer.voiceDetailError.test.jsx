/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  row: null,
  urlRow: { rowIndex: 0, module: "project", origin: "project" },
  useVoiceCallDetail: vi.fn(),
  voiceDrawerProps: vi.fn(),
  refetch: vi.fn(),
  setTestDetailDrawerOpen: vi.fn(),
  setCompareReplay: vi.fn(),
  setUrlState: vi.fn(),
  removeUrlState: vi.fn(),
}));

vi.mock("src/sections/test-detail/states", () => ({
  useTestDetailSideDrawerStoreShallow: (selector) =>
    selector({
      testDetailDrawerOpen: mocks.row,
      setTestDetailDrawerOpen: mocks.setTestDetailDrawerOpen,
      setCompareReplay: mocks.setCompareReplay,
      compareReplay: false,
    }),
}));

vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => [mocks.urlRow, mocks.setUrlState, mocks.removeUrlState],
}));

vi.mock("src/sections/agents/helper", () => ({
  useCallExecutionDetail: () => ({ data: undefined, isLoading: false }),
  useVoiceCallDetail: (...args) => mocks.useVoiceCallDetail(...args),
}));

vi.mock("src/components/VoiceDetailDrawerV2", () => ({
  default: (props) => {
    mocks.voiceDrawerProps(props);
    return <div data-testid="voice-detail-drawer" />;
  },
}));

vi.mock("src/components/ChatDetailDrawerV2", () => ({
  default: () => <div data-testid="chat-detail-drawer" />,
}));

vi.mock("src/components/show", () => ({
  ShowComponent: ({ condition, children }) => (condition ? children : null),
}));

vi.mock("src/hooks/useTestRunDetails", () => ({
  default: () => ({ data: undefined }),
}));

vi.mock("src/sections/agents/CallLogs/utils", () => ({
  transformMetricDetails: (row) => ({ metricDetails: row, evalMetrics: [] }),
}));

vi.mock("src/components/ComplexFilter/common", () => ({
  stripUiFilterKeys: (filters) => filters,
}));

vi.mock(
  "src/sections/test-detail/TestDetailDrawer/TestDetailDrawerScenarioTable",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/test-detail/TestDetailDrawer/TestDetailDrawerRightSection",
  () => ({ default: () => null }),
);
vi.mock("src/components/CallLogsDrawer/CustomCallLogHeader", () => ({
  default: () => null,
}));
vi.mock("src/components/CallLogsDetailDrawer/RightSection", () => ({
  default: () => null,
}));
vi.mock("src/components/CallLogsDetailDrawer/LeftSection", () => ({
  default: () => null,
}));
vi.mock("src/sections/test-detail/TestDetailDrawer/AudioPlayerCustom", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/test-detail/Skeletons/SkeltonForTestDeatilDrawer",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/test-detail/TestDetailDrawer/BasLineCompare/Skeletons",
  () => ({ HeaderSkeleton: () => null }),
);
vi.mock(
  "src/sections/test-detail/TestDetailDrawer/BasLineCompare/BaseLineVsReplay",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/test-detail/TestDetailDrawer/BasLineCompare/Header",
  () => ({ default: () => null }),
);
vi.mock("src/components/traceDetailDrawer/AnnotationSidebarContent", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: () => null,
}));

// Imported after the mocks above so the drawer picks them up.
import TestDetailSideDrawer from "../TestDetailSideDrawer";

// A project voice call opened from the call list. `ignoreCache` keeps the
// drawer from reloading the row by index on mount.
const voiceRow = {
  id: "trace-1",
  trace_id: "trace-1",
  project_id: "project-1",
  call_type: "Inbound",
  ignoreCache: true,
};

const voiceDetailResult = (overrides = {}) => ({
  data: undefined,
  isLoading: false,
  isError: false,
  error: null,
  isFetching: false,
  refetch: mocks.refetch,
  ...overrides,
});

const renderDrawer = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TestDetailSideDrawer
        drawerQueryKey={["callLogs", "project-1", "", 10, {}]}
        origin="project"
      />
    </QueryClientProvider>,
  );
};

const lastVoiceDrawerProps = () => mocks.voiceDrawerProps.mock.lastCall[0];

describe("TestDetailSideDrawer voice-call detail load errors", () => {
  beforeEach(() => {
    mocks.row = voiceRow;
    mocks.urlRow = { rowIndex: 0, module: "project", origin: "project" };
    mocks.useVoiceCallDetail.mockReset();
    mocks.voiceDrawerProps.mockClear();
    mocks.refetch.mockClear();
  });

  it.each([
    ["a 503", { statusCode: 503, message: "Temporarily unavailable" }],
    ["a 500", { statusCode: 500, message: "Server error" }],
    ["a network failure", { message: "Network Error" }],
  ])("shows the error state with a working Retry on %s", (_label, error) => {
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({ isError: true, error }),
    );

    renderDrawer();

    expect(screen.getByTestId("voice-detail-drawer")).toBeInTheDocument();
    expect(mocks.useVoiceCallDetail).toHaveBeenLastCalledWith("trace-1", {
      enabled: true,
      projectId: "project-1",
    });
    const props = lastVoiceDrawerProps();
    expect(props.loadError).toBe(true);
    expect(props.isLoading).toBe(false);

    props.onRetry();
    expect(mocks.refetch).toHaveBeenCalledTimes(1);
  });

  it("falls back to the list row on a 404", () => {
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({
        isError: true,
        error: { statusCode: 404, message: "Not found" },
      }),
    );

    renderDrawer();

    expect(lastVoiceDrawerProps().loadError).toBe(false);
    expect(lastVoiceDrawerProps().data.trace_id).toBe("trace-1");
  });

  it("shows the skeleton while a retry after a failure is in flight", () => {
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({
        isError: true,
        error: { statusCode: 503 },
        isFetching: true,
      }),
    );

    renderDrawer();

    expect(lastVoiceDrawerProps().isLoading).toBe(true);
    expect(lastVoiceDrawerProps().loadError).toBe(true);
  });

  it("shows the skeleton when a retry puts the query back to loading", () => {
    // With no cached data, a refetch after a failure reports loading and no
    // error; the drawer shows the skeleton, not the error state.
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({ isLoading: true, isFetching: true }),
    );

    renderDrawer();

    expect(lastVoiceDrawerProps().isLoading).toBe(true);
    expect(lastVoiceDrawerProps().loadError).toBe(false);
  });

  it("keeps a loaded call on screen during a background refetch", () => {
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({
        data: { trace_id: "trace-1", recordings: { mono: "audio.wav" } },
        isFetching: true,
      }),
    );

    renderDrawer();

    const props = lastVoiceDrawerProps();
    expect(props.isLoading).toBe(false);
    expect(props.loadError).toBe(false);
    expect(props.data.recordings).toEqual({ mono: "audio.wav" });
  });

  it("keeps a loaded call on screen when a later refetch fails", () => {
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({
        data: { trace_id: "trace-1", recordings: { mono: "audio.wav" } },
        isError: true,
        error: { statusCode: 503 },
      }),
    );

    renderDrawer();

    const props = lastVoiceDrawerProps();
    expect(props.loadError).toBe(false);
    expect(props.isLoading).toBe(false);
    expect(props.data.recordings).toEqual({ mono: "audio.wav" });
  });

  it("never shows the error state for a simulate call", () => {
    mocks.urlRow = { rowIndex: 0, module: "simulate", origin: "simulate" };
    mocks.useVoiceCallDetail.mockReturnValue(
      voiceDetailResult({ isError: true, error: { statusCode: 503 } }),
    );

    renderDrawer();

    expect(mocks.useVoiceCallDetail).toHaveBeenLastCalledWith(
      "trace-1",
      expect.objectContaining({ enabled: false }),
    );
    expect(lastVoiceDrawerProps().loadError).toBe(false);
  });
});
