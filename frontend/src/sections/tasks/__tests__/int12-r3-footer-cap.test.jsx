// Step 30 (INT12 r3): with "Pick 100 conversations" the footer said
// "100 conversations picked" while Data to evaluate and the Matching row
// estimated "3 conversations · 14 spans" for the same sample: two counts for
// one sample. The footer now words the pick as the cap it is.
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
describe("Create task footer: a group pick reads as a cap", () => {
  beforeEach(() => {
    harness.initialValues = null;
  });

  it("says up to N conversations, not N conversations picked", () => {
    harness.initialValues = {
      name: "Checkout",
      project: "project-1",
      evalsDetails: [{ id: "eval-config-1" }],
      rowType: "spans",
      runType: "historical",
      samplingPolicy: {
        mode: "closed",
        sampling_unit: "session",
        default: { target_n: 100 },
      },
    };
    renderPage();
    const summary = screen.queryByTestId("task-footer-summary");
    expect(summary).toHaveTextContent("up to 100 conversations");
    expect(summary).not.toHaveTextContent(/100 conversations picked/);
  });
});
