import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import ObserveHeader from "../ObserveHeader";

const h = vi.hoisted(() => ({
  observeId: "project-1",
  pathname: "/dashboard/observe/project-1/llm-tracing",
  search: "",
  excludeSimulationCalls: false,
  projectDetail: { source: "simulator", name: "Voice Sim" },
}));

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  keepPreviousData: (prev) => prev,
  useMutation: () => ({ mutate: vi.fn(), isPending: false }),
  useQuery: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
    isError: false,
  }),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: h.observeId }),
  useLocation: () => ({ pathname: h.pathname, search: h.search }),
}));

vi.mock("src/hooks/use-local-storage", () => ({
  getStorage: () => false,
  setStorage: vi.fn(),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: (key, initial) => {
    if (key === "remove_simulation_calls") {
      return [h.excludeSimulationCalls, vi.fn()];
    }
    return [initial, vi.fn()];
  },
}));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ authenticated: true, role: "Owner" }),
}));
vi.mock("src/api/project/project-detail", () => ({
  projectDetailQueryKey: (id) => ["project-detail", id],
  useGetProjectDetails: () => ({
    data: h.projectDetail,
    isPlaceholderData: false,
  }),
}));
vi.mock("../LLMTracing/common", () => ({
  useProjectList: () => ({ data: [], isLoading: false }),
  DOC_LINKS: {
    llmTracing: "https://example.test/tracing",
    sessions: "https://example.test/sessions",
    users: "https://example.test/users",
  },
}));
vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  resetSpanGridStore: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      getTraceForObserveExport: "/tracer/trace/get_trace_export_data/",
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
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));

describe("ObserveHeader bounded CSV export simulation_filter", () => {
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  beforeEach(() => {
    vi.clearAllMocks();
    h.observeId = "project-1";
    h.pathname = "/dashboard/observe/project-1/llm-tracing";
    h.search = "";
    h.excludeSimulationCalls = false;
    axios.get.mockResolvedValue({ data: "id,name\n1,real\n" });
    URL.createObjectURL = vi.fn(() => "blob:csv");
    URL.revokeObjectURL = vi.fn();
  });

  afterEach(() => {
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  });

  it("sends simulation_filter=exclude when Show simulated calls is off on LLM Tracing", async () => {
    h.excludeSimulationCalls = true;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: "Export CSV (bounded)" }));

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        "/tracer/trace/get_trace_export_data/",
        {
          params: {
            project_id: "project-1",
            simulation_filter: "exclude",
          },
          responseType: "text",
        },
      );
    });
  });

  it("omits simulation_filter when Show simulated calls is on", async () => {
    h.excludeSimulationCalls = false;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: "Export CSV (bounded)" }));

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        "/tracer/trace/get_trace_export_data/",
        {
          params: { project_id: "project-1" },
          responseType: "text",
        },
      );
    });
  });

  it("never sends simulation_filter on Sessions export", async () => {
    h.excludeSimulationCalls = true;
    h.pathname = "/dashboard/observe/project-1/sessions";
    render(<ObserveHeader text="Sessions" refreshData={vi.fn()} />);

    fireEvent.click(screen.getByRole("button", { name: "Export CSV (bounded)" }));

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        "/tracer/trace-session/get_trace_session_export_data/",
        {
          params: { project_id: "project-1" },
          responseType: "text",
        },
      );
    });
  });
});
