import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ProjectWrapperView, {
  resolveSelectedProjects,
} from "../ProjectWrapperView";

const MOCK_PROJECTS = [
  { id: "proj-1", name: "Checkout Assistant" },
  { id: "proj-2", name: "Support Triage" },
];

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useLocation: () => ({ pathname: "/dashboard/observe" }),
  };
});

vi.mock("../useObserveProjectPermissions", () => ({
  default: () => ({
    canCreate: true,
    canDelete: true,
    canEdit: true,
  }),
}));

vi.mock("src/api/project/observe-project-list", () => ({
  observeProjectsPageQuery: () => ({
    queryKey: ["observe-projects", "page-1"],
    queryFn: async () => ({
      rows: MOCK_PROJECTS,
      totalRows: MOCK_PROJECTS.length,
    }),
  }),
}));

vi.mock("../ObserveListView", async () => {
  const ReactLocal = await vi.importActual("react");
  return {
    default: ReactLocal.forwardRef(function MockObserveListView(
      { setSelectedRowsData },
      _ref,
    ) {
      return (
        <div>
          <button
            type="button"
            onClick={() => setSelectedRowsData(["proj-1"])}
          >
            Select One
          </button>
          <button
            type="button"
            onClick={() => setSelectedRowsData(["proj-1", "proj-2"])}
          >
            Select Two
          </button>
        </div>
      );
    }),
  };
});

vi.mock("../ExperimentListView", () => ({ default: () => null }));
vi.mock("../RightSection/ProjectRightSection", () => ({
  default: () => null,
}));

describe("ProjectWrapperView bulk and single delete confirmation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("maps string project IDs to loaded project names", () => {
    expect(resolveSelectedProjects(["proj-1", "proj-2"], MOCK_PROJECTS)).toEqual(
      [
        { id: "proj-1", name: "Checkout Assistant" },
        { id: "proj-2", name: "Support Triage" },
      ],
    );
  });

  it("shows the real project name for a single selected project and lists both names for two selected projects", async () => {
    render(<ProjectWrapperView />);

    await waitFor(() => {
      expect(screen.getByText("Select One")).toBeInTheDocument();
    });

    // Single selection -> real name, never "this project"
    fireEvent.click(screen.getByText("Select One"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    expect(
      await screen.findByText(
        /Are you sure you want to delete project "Checkout Assistant"\?/,
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /cancel/i }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    // Multi selection -> both project names listed in bullets
    fireEvent.click(screen.getByText("Select Two"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    const list = await screen.findByTestId("bulk-delete-project-names");
    expect(list).toHaveTextContent("Checkout Assistant");
    expect(list).toHaveTextContent("Support Triage");
  });

  it.each([
    [
      "Select One",
      "The project and its settings are removed right away. Cleanup of its traces, spans, evaluations, and scores continues in the background.",
    ],
    [
      "Select Two",
      "The projects and their settings are removed right away. Cleanup of their traces, spans, evaluations, and scores continues in the background.",
    ],
  ])(
    "says what is removed now and what later after %s",
    async (selection, copy) => {
      render(<ProjectWrapperView />);

      fireEvent.click(await screen.findByText(selection));
      fireEvent.click(screen.getByRole("button", { name: /delete/i }));

      expect(await screen.findByText(copy)).toBeInTheDocument();
      expect(screen.queryByText(/permanently/i)).not.toBeInTheDocument();
    },
  );
});
