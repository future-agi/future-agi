import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useNavigate,
  useParams,
} from "react-router-dom";

const axiosMock = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: axiosMock,
  endpoints: {
    project: {
      projectExperimentDetail: (id) => `/tracer/project/${id}/`,
      projectObserveList: "/tracer/project/list_projects/",
      listProjects: () => "/tracer/project/list_project_ids/",
    },
  },
}));

// Partial: ObservePage reaches the app snackbar, which styles notistack's MaterialDesignContent.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/tag-picker", () => {
  const MockTagPicker = ({ tags, onChange, disabled }) => (
    <div>
      <div data-testid="header-tags">{(tags || []).join(",")}</div>
      <button
        type="button"
        disabled={disabled}
        onClick={() => onChange([...(tags || []), "v2"])}
      >
        Add tag
      </button>
    </div>
  );
  MockTagPicker.propTypes = {
    tags: PropTypes.array,
    onChange: PropTypes.func,
    disabled: PropTypes.bool,
  };
  return { default: MockTagPicker };
});

vi.mock("../../project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({
    headerConfig: {},
    setActiveViewConfig: vi.fn(),
  }),
}));

vi.mock("src/components/observe-tabs", () => ({
  ObserveTabBar: () => null,
  ViewConfigModal: () => null,
  TabContextMenu: () => null,
}));

vi.mock("../LLMTracing/tabStore", () => ({
  useTabStore: { getState: () => ({ isDirty: false }) },
  useTabStoreShallow: () => ({
    createModalOpen: false,
    editModalView: null,
    contextMenuAnchor: null,
    openEditModal: vi.fn(),
    closeCreateModal: vi.fn(),
    closeContextMenu: vi.fn(),
    startRenaming: vi.fn(),
  }),
  resetTabStore: vi.fn(),
}));

vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  useLLMTracingStore: {
    getState: () => ({
      resetStates: vi.fn(),
      initUrlState_traceDetailDrawerOpen: vi.fn(),
      initUrlState_spanDetailDrawerOpen: vi.fn(),
    }),
  },
}));

vi.mock("../SessionsView/ReplaySessions/store", () => ({
  resetReplaySessionsStore: vi.fn(),
  resetSessionsGridStore: vi.fn(),
}));

vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: undefined }),
  useGetSavedView: () => ({
    data: undefined,
    isPending: false,
    isError: false,
  }),
  savedViewsKey: (projectId) => ["saved-views", projectId],
  classifySavedViewError: () => ({ kind: "unavailable_record" }),
  removeSavedViewFromCache: vi.fn(),
}));

vi.mock("../ReplayDrawer/ReplayDrawer", () => ({
  default: () => null,
}));

// Faithful ObserveHeader probe: passively subscribes with enabled=false and
// mounts the real TagEditor, matching ObserveHeader.jsx.
vi.mock("../ObserveHeader", () => ({
  default: function MockObserveHeader() {
    const { observeId } = useParams();
    const { data } = useGetProjectDetails(observeId, false);
    return (
      <div>
        <div data-testid="header-source">{data?.source ?? ""}</div>
        {observeId && <TagEditor projectId={observeId} />}
      </div>
    );
  },
}));

import {
  projectDetailQueryKey,
  projectDetailWithTracesQueryKey,
  useGetProjectDetails,
} from "src/api/project/project-detail";
import TagEditor from "src/sections/project/TagEditor";
import ObservePage from "../ObservePage";

function TracingViewProbe() {
  const { observeId } = useParams();
  const { data, isPlaceholderData } = useGetProjectDetails(
    observeId,
    true,
    true,
    { includeHasVoiceCalls: true },
  );
  const summary = data
    ? [
        data.id,
        data.source,
        String(data.has_traces),
        String(data.has_voice_calls),
        String(isPlaceholderData),
      ].join("|")
    : "";
  return <div data-testid="tracing-detail">{summary}</div>;
}

function NavButton({ to, label }) {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(to)}>
      {label}
    </button>
  );
}

NavButton.propTypes = {
  to: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
};

const detailResponse = (id, overrides = {}) => ({
  status: 200,
  data: {
    status: true,
    result: {
      id,
      name: `Project ${id}`,
      source: "observe",
      tags: ["prod"],
      ...overrides,
    },
  },
});

const deferred = () => {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
};

describe("ObservePage single project detail fetch on tracing route", () => {
  let queryClient;

  beforeEach(() => {
    axiosMock.get.mockReset();
    axiosMock.patch.mockReset();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    cleanup();
    queryClient.clear();
  });

  it("shares one include_has_traces fetch on the tracing route", async () => {
    axiosMock.get.mockResolvedValue(
      detailResponse("proj-1", { has_traces: true, has_voice_calls: false }),
    );

    const view = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={["/dashboard/observe/proj-1/llm-tracing"]}
        >
          <NavButton
            to="/dashboard/observe/proj-1/sessions"
            label="Go sessions"
          />
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="llm-tracing" element={<TracingViewProbe />} />
              <Route path="sessions" element={<div>sessions tab</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("tracing-detail")).toHaveTextContent(
        "proj-1|observe|true|false|false",
      ),
    );
    expect(screen.getByTestId("header-source")).toHaveTextContent("observe");
    expect(screen.getByTestId("header-tags")).toHaveTextContent("prod");

    expect(axiosMock.get).toHaveBeenCalledTimes(1);
    expect(axiosMock.get).toHaveBeenCalledWith("/tracer/project/proj-1/", {
      params: { include_has_traces: true },
    });
    expect(
      queryClient.getQueryData(projectDetailWithTracesQueryKey("proj-1")),
    ).toBeDefined();
    expect(
      queryClient.getQueryData(projectDetailQueryKey("proj-1")),
    ).toBeDefined();

    // Switching to a non-tracing tab reuses the seeded base cache entry.
    fireEvent.click(screen.getByRole("button", { name: "Go sessions" }));
    await waitFor(() =>
      expect(screen.getByText("sessions tab")).toBeInTheDocument(),
    );
    expect(axiosMock.get).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("keeps plain detail fetch on non-tracing observe routes", async () => {
    axiosMock.get.mockResolvedValue(detailResponse("proj-1"));

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/observe/proj-1/sessions"]}>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="sessions" element={<div>sessions tab</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("header-source")).toHaveTextContent("observe"),
    );
    expect(screen.getByTestId("header-tags")).toHaveTextContent("prod");
    expect(axiosMock.get).toHaveBeenCalledTimes(1);
    expect(axiosMock.get).toHaveBeenCalledWith("/tracer/project/proj-1/");
    expect(
      queryClient.getQueryData(projectDetailWithTracesQueryKey("proj-1")),
    ).toBeUndefined();
  });

  it("keeps placeholder behavior across tracing project switches", async () => {
    const second = deferred();
    axiosMock.get
      .mockResolvedValueOnce(
        detailResponse("proj-1", { has_traces: true, has_voice_calls: false }),
      )
      .mockReturnValueOnce(second.promise);

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={["/dashboard/observe/proj-1/llm-tracing"]}
        >
          <NavButton
            to="/dashboard/observe/proj-2/llm-tracing"
            label="Switch project"
          />
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="llm-tracing" element={<TracingViewProbe />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("tracing-detail")).toHaveTextContent(
        "proj-1|observe|true|false|false",
      ),
    );
    expect(axiosMock.get).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Switch project" }));
    await waitFor(() => expect(axiosMock.get).toHaveBeenCalledTimes(2));
    expect(axiosMock.get).toHaveBeenNthCalledWith(
      2,
      "/tracer/project/proj-2/",
      { params: { include_has_traces: true } },
    );
    expect(screen.getByTestId("tracing-detail")).toHaveTextContent(
      "proj-1|observe|true|false|true",
    );

    await act(async () => {
      second.resolve(
        detailResponse("proj-2", {
          source: "simulator",
          has_traces: true,
          has_voice_calls: true,
        }),
      );
    });
    await waitFor(() =>
      expect(screen.getByTestId("tracing-detail")).toHaveTextContent(
        "proj-2|simulator|true|true|false",
      ),
    );
    expect(axiosMock.get).toHaveBeenCalledTimes(2);
  });

  it("syncs tracing tags after sessions and grid tag edits", async () => {
    const plainKey = projectDetailQueryKey("proj-1");
    const voiceKey = projectDetailWithTracesQueryKey("proj-1");

    axiosMock.get.mockResolvedValueOnce(
      detailResponse("proj-1", { has_traces: true, has_voice_calls: true }),
    );
    axiosMock.patch.mockResolvedValueOnce({
      data: { result: { tags: ["prod", "v2"] } },
    });
    const sessionsRefetch = deferred();
    axiosMock.get.mockReturnValueOnce(sessionsRefetch.promise);

    const view = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter
          initialEntries={["/dashboard/observe/proj-1/llm-tracing"]}
        >
          <NavButton
            to="/dashboard/observe/proj-1/sessions"
            label="Go sessions"
          />
          <NavButton
            to="/dashboard/observe/proj-1/llm-tracing"
            label="Go tracing"
          />
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="llm-tracing" element={<TracingViewProbe />} />
              <Route path="sessions" element={<div>sessions tab</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("header-tags")).toHaveTextContent("prod"),
    );

    // Switch to sessions (includeTraces=false) and edit tags in header.
    fireEvent.click(screen.getByRole("button", { name: "Go sessions" }));
    await waitFor(() =>
      expect(screen.getByText("sessions tab")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add tag" }));

    await waitFor(() => expect(axiosMock.patch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(axiosMock.get).toHaveBeenCalledTimes(2));
    expect(queryClient.getQueryData(voiceKey)?.data?.result).toMatchObject({
      tags: ["prod", "v2"],
      has_traces: true,
      has_voice_calls: true,
    });
    await waitFor(() =>
      expect(queryClient.getQueryState(voiceKey)?.isInvalidated).toBe(true),
    );

    await act(async () => {
      sessionsRefetch.resolve(
        detailResponse("proj-1", { tags: ["prod", "v2"] }),
      );
    });
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: plainKey })).toBe(0),
    );

    // Failed edit on sessions rolls back sibling tags while preserving voice flags.
    axiosMock.patch.mockRejectedValueOnce(new Error("patch failed"));
    axiosMock.get.mockResolvedValueOnce(
      detailResponse("proj-1", { tags: ["prod", "v2"] }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add tag" }));
    await waitFor(() => expect(axiosMock.patch).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(axiosMock.get).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: plainKey })).toBe(0),
    );
    expect(queryClient.getQueryData(voiceKey)?.data?.result).toMatchObject({
      tags: ["prod", "v2"],
      has_traces: true,
      has_voice_calls: true,
    });
    expect(queryClient.getQueryState(voiceKey)?.isInvalidated).toBe(true);

    // Returning to tracing refetches, keeps tags, and preserves voice flags.
    axiosMock.get.mockResolvedValueOnce(
      detailResponse("proj-1", {
        tags: ["prod", "v2"],
        has_traces: true,
        has_voice_calls: true,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Go tracing" }));
    await waitFor(() => expect(axiosMock.get).toHaveBeenCalledTimes(4));
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: voiceKey })).toBe(0),
    );
    await waitFor(() =>
      expect(screen.getByTestId("tracing-detail")).toHaveTextContent(
        "proj-1|observe|true|true|false",
      ),
    );
    expect(screen.getByTestId("header-tags")).toHaveTextContent("prod,v2");
    expect(queryClient.getQueryState(voiceKey)?.isInvalidated).toBe(false);

    // Grid-row (fromList) edit updates both plain and voice cached entries.
    view.unmount();
    axiosMock.patch.mockResolvedValueOnce({
      data: { result: { tags: ["prod", "v2", "saved"] } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <TagEditor projectId="proj-1" tags={["prod", "v2"]} variant="list" />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Add tag" }));
    await waitFor(() => expect(axiosMock.patch).toHaveBeenCalledTimes(3));
    await waitFor(() => {
      const voice = queryClient.getQueryData(voiceKey)?.data?.result;
      expect(voice).toMatchObject({
        tags: ["prod", "v2", "saved"],
        has_traces: true,
        has_voice_calls: true,
      });
    });
    const plainTags = queryClient.getQueryData(plainKey)?.data?.result?.tags;
    expect(plainTags).toEqual(["prod", "v2", "saved"]);
    await waitFor(() =>
      expect(queryClient.getQueryState(voiceKey)?.isInvalidated).toBe(true),
    );
    expect(queryClient.getQueryState(plainKey)?.isInvalidated).toBe(true);
    expect(axiosMock.get).toHaveBeenCalledTimes(4);
  });
});
