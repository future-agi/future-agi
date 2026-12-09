/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskCreatePage from "../TaskCreatePage";

const harness = vi.hoisted(() => ({ initialValues: null, panelProps: null }));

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
    initialValues: harness.initialValues,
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
vi.mock("../components/TaskLivePreview", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef(() => null) };
});

// Records the props the page hands the form so the test can read them.
vi.mock("../components/TaskConfigPanel", () => ({
  default: function FormPanelStub(props) {
    harness.panelProps = props;
    return null;
  },
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TaskCreatePage />
    </QueryClientProvider>,
  );

describe("Create task footer: one summary line", () => {
  beforeEach(() => {
    harness.initialValues = null;
  });

  it("says what the task will do on the left once the form is complete", () => {
    harness.initialValues = {
      name: "Checkout",
      project: "project-1",
      evalsDetails: [{ id: "eval-config-1" }],
      samplingRate: 25,
      rowType: "spans",
      runType: "continuous",
    };
    renderPage();
    const summary = screen.getByTestId("task-footer-summary");
    expect(summary).toHaveTextContent(
      "1 evaluation · 25% of matching spans · new incoming data",
    );
    // One line that truncates rather than wrapping.
    expect(getComputedStyle(summary).whiteSpace).toBe("nowrap");
    expect(getComputedStyle(summary).textOverflow).toBe("ellipsis");
  });

  it("names what still blocks saving in the same line", () => {
    harness.initialValues = { name: "Checkout", project: "project-1" };
    renderPage();
    expect(screen.getByTestId("task-footer-summary")).toHaveTextContent(
      "Add at least one evaluation",
    );
  });
});
