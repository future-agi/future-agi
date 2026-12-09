// Create task with no Observe project in the workspace: there is nothing a
// task can run on, so Create task is off and the footer says why. Create
// task is the app's primary (purple) button, not the neutral dark one.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskCreatePage from "../TaskCreatePage";
import { productionTheme } from "../components/__tests__/samplingContrastTestUtils";

const harness = vi.hoisted(() => ({ noObserveProjects: true }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useSearchParams: () => [new URLSearchParams()],
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    project: { createEvalTask: () => "/tracer/eval-task/" },
  },
}));
vi.mock("../hooks/useTaskDraft", () => ({
  useTaskDraft: () => ({
    initialValues: null,
    save: vi.fn(),
    clear: vi.fn(),
  }),
}));
vi.mock("../hooks/useObserveProjects", () => ({
  useObserveProjects: () => ({
    projectsList: harness.noObserveProjects ? [] : [{ id: "p1", name: "A" }],
    projectsListLoaded: true,
    noObserveProjects: harness.noObserveProjects,
  }),
}));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));
vi.mock("../components/TaskHeader", () => ({ default: () => null }));
vi.mock("../components/TaskConfigPanel", () => ({ default: () => null }));
vi.mock("../components/TaskLivePreview", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef(() => null) };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const REASON = "Set up an Observe project to create a task.";

const renderPage = (options) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TaskCreatePage />
    </QueryClientProvider>,
    options,
  );

describe("Create task with no Observe project", () => {
  beforeEach(() => {
    harness.noObserveProjects = true;
  });

  it("turns Create task off and says why beside it", () => {
    renderPage();
    const create = screen.getByRole("button", { name: "Create task" });
    expect(create).toBeDisabled();
    const reason = screen.getByText(REASON);
    expect(reason).toBeVisible();
    expect(create).toHaveAttribute("aria-describedby", reason.id);
    expect(create).toHaveAccessibleDescription(REASON);
    // Plain text, not an alarm: nothing is wrong with what the user did.
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps Create task on, with no reason line, once a project exists", () => {
    harness.noObserveProjects = false;
    renderPage();
    expect(screen.getByRole("button", { name: "Create task" })).toBeEnabled();
    expect(screen.queryByText(REASON)).toBeNull();
  });

  // The app theme makes a button neutral unless it names a colour, so this
  // renders with that theme, in both modes.
  it.each([
    ["light", true],
    ["light", false],
    ["dark", true],
    ["dark", false],
  ])(
    "uses the app's primary colour for Create task (%s, no project: %s)",
    (mode, none) => {
      harness.noObserveProjects = none;
      renderPage({ theme: productionTheme(mode) });
      const create = screen.getByRole("button", { name: "Create task" });
      expect(create).toHaveClass("MuiButton-containedPrimary");
      expect(create).not.toHaveClass("MuiButton-containedInherit");
    },
  );
});
