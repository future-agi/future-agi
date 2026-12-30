import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ObserveHeader from "../ObserveHeader";

const h = vi.hoisted(() => ({
  canEdit: false,
  tagEditorProps: null,
}));

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  keepPreviousData: (prev) => prev,
  useMutation: vi.fn(),
  useQuery: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
    isError: false,
  }),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: "project-1" }),
  useLocation: () => ({ pathname: "/dashboard/observe/project-1/llm-tracing" }),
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
  useSafeAuthContext: () => ({ authenticated: true, role: "Viewer" }),
}));
vi.mock("src/api/project/project-detail", () => ({
  projectDetailQueryKey: (id) => ["project-detail", id],
  useGetProjectDetails: () => ({
    data: { name: "Demo Project", source: "traces" },
    isPlaceholderData: false,
  }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: h.canEdit, canDelete: false }),
}));
vi.mock("../LLMTracing/common", () => ({
  PROJECT_SWITCHER_LIMIT: 50,
  useProjectList: () => ({
    data: [{ value: "project-1", label: "Demo Project" }],
    isLoading: false,
  }),
  useProjectSwitcherPage: () => ({
    data: {
      projects: [{ id: "project-1", name: "Demo Project", trace_type: "observe" }],
      has_more: false,
    },
    isLoading: false,
    isFetching: false,
    isPlaceholderData: false,
  }),
  DOC_LINKS: {
    llmTracing: "https://example.test/tracing",
    sessions: "https://example.test/sessions",
    users: "https://example.test/users",
  },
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
vi.mock("src/sections/project/TagEditor", () => ({
  default: (props) => {
    h.tagEditorProps = props;
    return null;
  },
}));
vi.mock("../../project-detail/ConfigureProject", () => ({
  default: () => null,
}));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));

describe("ObserveHeader TagEditor permissions", () => {
  beforeEach(() => {
    h.canEdit = false;
    h.tagEditorProps = null;
  });

  it("passes readOnly=true to TagEditor when user cannot edit the project", () => {
    h.canEdit = false;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    expect(h.tagEditorProps).not.toBeNull();
    expect(h.tagEditorProps.projectId).toBe("project-1");
    expect(h.tagEditorProps.readOnly).toBe(true);
  });

  it("passes readOnly=false to TagEditor when user can edit the project", () => {
    h.canEdit = true;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    expect(h.tagEditorProps).not.toBeNull();
    expect(h.tagEditorProps.projectId).toBe("project-1");
    expect(h.tagEditorProps.readOnly).toBe(false);
  });

  it("hides the project Share button when user cannot edit the project", () => {
    h.canEdit = false;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    expect(
      screen.queryByRole("button", { name: "Share project" }),
    ).not.toBeInTheDocument();
  });

  it("shows the project Share button when user can edit the project", () => {
    h.canEdit = true;
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    expect(
      screen.getByRole("button", { name: "Share project" }),
    ).toBeInTheDocument();
  });
});
