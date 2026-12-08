import React from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskCreatePage from "../TaskCreatePage";

const harness = vi.hoisted(() => ({
  navigate: vi.fn(),
  searchParams: new URLSearchParams(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => harness.navigate,
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useSearchParams: () => [harness.searchParams],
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

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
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

const renderCreate = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { mutations: { retry: false } } })
      }
    >
      <TaskCreatePage />
    </QueryClientProvider>,
  );

describe("Task Create cancel destination", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    harness.searchParams = new URLSearchParams();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "keeps cancel navigation inside the app (returnTo=%j)",
    async (returnTo) => {
      harness.searchParams = new URLSearchParams({ returnTo });
      renderCreate();

      await userEvent.setup().click(
        screen.getByRole("button", { name: "Cancel" }),
      );

      expect(harness.navigate).toHaveBeenCalledTimes(1);
      expect(harness.navigate).toHaveBeenCalledWith("/dashboard/tasks");
    },
  );

  it("returns to an in-app path on cancel", async () => {
    harness.searchParams = new URLSearchParams({
      returnTo: "/dashboard/observe/project-1?tab=traces",
    });
    renderCreate();

    await userEvent.setup().click(
      screen.getByRole("button", { name: "Cancel" }),
    );

    expect(harness.navigate).toHaveBeenCalledTimes(1);
    expect(harness.navigate).toHaveBeenCalledWith(
      "/dashboard/observe/project-1?tab=traces",
    );
  });
});
