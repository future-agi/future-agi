import React from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import TaskCreatePage from "../TaskCreatePage";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn().mockResolvedValue({ data: {} }) },
  endpoints: {
    project: {
      createEvalTask: () => "/tracer/eval-task/",
      listProjects: () => "/projects",
    },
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
  // eslint-disable-next-line react/prop-types
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));
vi.mock("../components/TaskHeader", () => ({ default: () => null }));
vi.mock("../components/TaskLivePreview", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef(() => null) };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

// The real Task Name and Project fields, without the rest of the panel.
vi.mock("../components/TaskConfigPanel", async () => {
  const { default: FormTextFieldV2 } = await import(
    "src/components/FormTextField/FormTextFieldV2"
  );
  const { default: TaskProjectField } = await import(
    "../components/TaskProjectField"
  );
  // eslint-disable-next-line react/prop-types
  function Fields({ control }) {
    return (
      <div>
        <FormTextFieldV2
          control={control}
          fieldName="name"
          label="Task Name"
          required
        />
        <TaskProjectField
          control={control}
          options={[{ label: "Checkout agent", value: "project-a" }]}
          onChange={() => {}}
        />
      </div>
    );
  }
  return { default: Fields };
});

const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TaskCreatePage />
    </QueryClientProvider>,
  );

describe("Create task validation is calm", () => {
  it("shows no error before the person has done anything", () => {
    renderPage();
    expect(screen.queryByText("Name is required")).not.toBeInTheDocument();
    expect(screen.queryByText("Project is required")).not.toBeInTheDocument();
  });

  it("shows a field's error when the person leaves it empty, and clears it once it is valid", async () => {
    const user = userEvent.setup();
    renderPage();
    const name = screen.getByLabelText(/Task Name/);
    await user.click(name);
    await user.tab();
    expect(await screen.findByText("Name is required")).toBeVisible();
    expect(screen.queryByText("Project is required")).not.toBeInTheDocument();

    await user.type(name, "Nightly checks");
    await waitFor(() =>
      expect(screen.queryByText("Name is required")).not.toBeInTheDocument(),
    );
  });

  it("shows every missing field after Create task, and picking a project clears only its own error", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "Create task" }));
    expect(await screen.findByText("Name is required")).toBeVisible();
    expect(screen.getByText("Project is required")).toBeVisible();

    await user.click(screen.getByLabelText(/Project/));
    await user.click(
      await screen.findByRole("option", { name: "Checkout agent" }),
    );
    await waitFor(() =>
      expect(screen.queryByText("Project is required")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Name is required")).toBeVisible();
  });
});
