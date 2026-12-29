import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { useGetProjectDetails } from "src/api/project/project-detail";
import axios from "src/utils/axios";
import ObserveHeader from "../ObserveHeader";

const OBSERVE_ID = "project-current";

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: OBSERVE_ID }),
  useLocation: () => ({ pathname: `/dashboard/observe/${OBSERVE_ID}/llm-tracing` }),
}));

vi.mock("src/hooks/use-local-storage", () => ({
  getStorage: () => false,
  setStorage: vi.fn(),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: (_key, initial) => [initial, vi.fn()],
}));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ authenticated: true, role: "Owner" }),
}));
vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  resetSpanGridStore: vi.fn(),
  useLLMTracingStore: {
    getState: () => ({
      resetStates: vi.fn(),
      initUrlState_traceDetailDrawerOpen: vi.fn(),
      initUrlState_spanDetailDrawerOpen: vi.fn(),
    }),
  },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      listProjects: () => "/tracer/project/list_project_ids/",
      projectExperimentDetail: (id) => `/tracer/project/${id}/`,
      getTraceForObserveExport: "/tracer/trace/get_trace_export_data/",
      getSpansForObserveExport:
        "/tracer/observation-span/get_spans_export_data/",
      projectSessionListExport:
        "/tracer/trace-session/get_trace_session_export_data/",
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={icon} />,
}));
vi.mock("src/components/tooltip/CustomTooltip", () => {
  const MockTooltip = ({ children }) => children;
  MockTooltip.propTypes = { children: PropTypes.node };
  return { default: MockTooltip };
});
vi.mock("../SharedComponents", () => {
  const MockObserveIconButton = ({ children, ...props }) => (
    <button type="button" {...props}>
      {children}
    </button>
  );
  MockObserveIconButton.propTypes = { children: PropTypes.node };
  return { ObserveIconButton: MockObserveIconButton };
});
vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("src/sections/project/TagEditor", () => ({ default: () => null }));
vi.mock("../../project-detail/ConfigureProject", () => ({
  default: () => null,
}));
vi.mock("src/components/FormSearchField/FormSearchField", () => {
  const MockSearchField = ({ placeholder, searchQuery, onChange }) => (
    <input
      placeholder={placeholder}
      value={searchQuery}
      onChange={onChange}
    />
  );
  MockSearchField.propTypes = {
    placeholder: PropTypes.string,
    searchQuery: PropTypes.string,
    onChange: PropTypes.func,
  };
  return { default: MockSearchField };
});
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: false }),
}));
vi.mock("../ProjectAgentLink", () => ({ default: () => null }));
vi.mock("src/sections/topics/why/ProjectChangesLink", () => ({
  default: () => null,
}));

const makeResponse = (projects, hasMore = false) => ({
  data: {
    status: true,
    result: { projects, has_more: hasMore },
  },
});

const PROJECT_RESPONSE = {
  data: {
    status: true,
    result: { id: OBSERVE_ID, name: "Current", source: "traces" },
  },
};

const newQueryClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

const renderHeader = () => {
  const queryClient = newQueryClient();
  queryClient.setQueryData(["project-detail", OBSERVE_ID], PROJECT_RESPONSE);
  return render(
    <QueryClientProvider client={queryClient}>
      <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />
    </QueryClientProvider>,
  );
};

describe("ObserveHeader bounded project switcher", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows the current project name from project detail and does not fetch list_project_ids on mount", () => {
    renderHeader();

    expect(screen.getByText("Current")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("says that it is loading until the project's name is here", async () => {
    let answer;
    axios.get.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    // The page around the header is the one that reads the project.
    const Page = () => {
      useGetProjectDetails(OBSERVE_ID);
      return <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />;
    };
    render(
      <QueryClientProvider client={newQueryClient()}>
        <Page />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText("Select a project")).not.toBeInTheDocument();
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(`/tracer/project/${OBSERVE_ID}/`),
    );

    answer(PROJECT_RESPONSE);
    expect(await screen.findByText("Current")).toBeInTheDocument();
    expect(screen.queryByText("Loading…")).not.toBeInTheDocument();
  });

  it("fetches a bounded page on dropdown open and searches on the server without client filtering", async () => {
    axios.get
      .mockResolvedValueOnce(
        makeResponse(
          [
            { id: "p-1", name: "Alpha", trace_type: "observe" },
            { id: "p-2", name: "Beta", trace_type: "observe" },
          ],
          false,
        ),
      )
      .mockResolvedValueOnce(
        makeResponse(
          [{ id: "p-3", name: "ServerMatchedRow", trace_type: "observe" }],
          false,
        ),
      );

    renderHeader();
    fireEvent.click(screen.getByText("Current"));

    await waitFor(() => {
      expect(screen.getByText("Alpha")).toBeInTheDocument();
      expect(screen.getByText("Beta")).toBeInTheDocument();
    });
    expect(axios.get).toHaveBeenNthCalledWith(
      1,
      "/tracer/project/list_project_ids/",
      { params: { project_type: "observe", limit: 50 } },
    );

    const searchInput = screen.getByPlaceholderText("Search projects...");
    fireEvent.change(searchInput, { target: { value: "foo" } });

    await waitFor(() => {
      expect(screen.getByText("ServerMatchedRow")).toBeInTheDocument();
    });
    expect(axios.get).toHaveBeenNthCalledWith(
      2,
      "/tracer/project/list_project_ids/",
      { params: { project_type: "observe", limit: 50, name: "foo" } },
    );
    expect(screen.queryByText("Alpha")).not.toBeInTheDocument();
  });

  it("shows the appropriate truncation notice when has_more is true with and without search", async () => {
    axios.get
      .mockResolvedValueOnce(
        makeResponse([{ id: "p-1", name: "Alpha", trace_type: "observe" }], true),
      )
      .mockResolvedValueOnce(
        makeResponse(
          [{ id: "p-2", name: "Alpha Two", trace_type: "observe" }],
          true,
        ),
      );

    renderHeader();
    fireEvent.click(screen.getByText("Current"));

    await waitFor(() => {
      expect(
        screen.getByText("Showing the first 50 projects. Type to search."),
      ).toBeInTheDocument();
    });

    const searchInput = screen.getByPlaceholderText("Search projects...");
    fireEvent.change(searchInput, { target: { value: "alpha" } });

    await waitFor(() => {
      expect(
        screen.getByText("Showing the first 50 matches. Refine your search."),
      ).toBeInTheDocument();
    });
    expect(
      screen.queryByText("Showing the first 50 projects. Type to search."),
    ).not.toBeInTheDocument();
  });

  it("omits the truncation notice when has_more is false", async () => {
    axios.get.mockResolvedValueOnce(
      makeResponse([{ id: "p-1", name: "Alpha", trace_type: "observe" }], false),
    );

    renderHeader();
    fireEvent.click(screen.getByText("Current"));

    await waitFor(() => {
      expect(screen.getByText("Alpha")).toBeInTheDocument();
    });
    expect(
      screen.queryByText(/Showing the first 50/i),
    ).not.toBeInTheDocument();
  });

  it("shows the loading state instead of stale rows while a new search request is pending", async () => {
    let resolveSearch;
    const pendingSearch = new Promise((resolve) => {
      resolveSearch = resolve;
    });

    axios.get
      .mockResolvedValueOnce(
        makeResponse(
          [
            { id: "p-1", name: "Row A", trace_type: "observe" },
            { id: "p-2", name: "Row B", trace_type: "observe" },
          ],
          false,
        ),
      )
      .mockReturnValueOnce(pendingSearch);

    renderHeader();
    fireEvent.click(screen.getByText("Current"));

    await waitFor(() => {
      expect(screen.getByText("Row A")).toBeInTheDocument();
      expect(screen.getByText("Row B")).toBeInTheDocument();
    });

    const searchInput = screen.getByPlaceholderText("Search projects...");
    fireEvent.change(searchInput, { target: { value: "foo" } });

    await waitFor(() => {
      expect(screen.getByText("Loading projects...")).toBeInTheDocument();
    });
    expect(screen.queryByText("Row A")).not.toBeInTheDocument();
    expect(screen.queryByText("No projects found")).not.toBeInTheDocument();

    resolveSearch(
      makeResponse([{ id: "p-3", name: "Row C", trace_type: "observe" }], false),
    );

    await waitFor(() => {
      expect(screen.getByText("Row C")).toBeInTheDocument();
    });
    expect(screen.queryByText("Row A")).not.toBeInTheDocument();
  });

  it("renders exactly 50 menu items for a full bounded page", async () => {
    const fifty = Array.from({ length: 50 }, (_, idx) => ({
      id: `p-${idx + 1}`,
      name: `Project ${idx + 1}`,
      trace_type: "observe",
    }));
    axios.get.mockResolvedValueOnce(makeResponse(fifty, true));

    renderHeader();
    fireEvent.click(screen.getByText("Current"));

    await waitFor(() => {
      expect(screen.getAllByRole("menuitem")).toHaveLength(50);
    });
  });
});
