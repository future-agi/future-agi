/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TaskConfigPanel from "../TaskConfigPanel";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock, post: vi.fn(), patch: vi.fn() },
  endpoints: {
    project: {
      listProjects: () => "/projects",
      createEvalTaskConfig: () => "/eval-task-config",
      updateEvalTaskConfig: (id) => `/eval-task-config/${id}`,
    },
  },
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: undefined, isSuccess: false }),
}));

// The picker's own menu is covered by FormSelectMenus tests; here only the
// options and the empty-list text the panel hands it matter.
vi.mock("../TaskProjectField", () => ({
  default: ({ options, noOptionsText }) => (
    <div data-testid="project-select">
      <span>Project</span>
      {options.map((option) => (
        <span key={option.value}>{option.label}</span>
      ))}
      {options.length === 0 && (
        <span data-testid="project-no-options">{noOptionsText}</span>
      )}
    </div>
  ),
}));

vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));
vi.mock("../TaskFilterBar", () => ({ default: () => null }));
vi.mock("../TaskSchedulingSection", () => ({ default: () => null }));
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: () => null,
  serializeEvalConfig: vi.fn(),
}));
vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: () => null,
}));
vi.mock("src/components/tabs/tabs", () => ({
  SegmentedTabs: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/components/ComplexFilter/FilterErrorBoundary", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const projectList = (projects) => ({ data: { result: { projects } } });

const Harness = ({ projectLocked = false, bottomInset }) => {
  const { control, setValue, getValues } = useForm({
    defaultValues: {
      name: "",
      project: "",
      rowType: "spans",
      filters: [],
      evalsDetails: [],
    },
  });
  return (
    <TaskConfigPanel
      mode={projectLocked ? "edit" : "create"}
      control={control}
      setValue={setValue}
      getValues={getValues}
      projectLocked={projectLocked}
      bottomInset={bottomInset}
      initialProjectName={projectLocked ? "Checkout agent" : null}
    />
  );
};

const renderPanel = (props = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Harness {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...rendered, queryClient };
};

const scrollArea = (container) => {
  let node = container.querySelector('[class*="MuiBox-root"]');
  const all = [...container.querySelectorAll("div")];
  node = all.find((el) => getComputedStyle(el).overflow === "auto");
  return node;
};

describe("TaskConfigPanel room under the last control", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue(projectList([]));
  });

  it("pads the scroll area by the footer's height plus 16 px", () => {
    const { container } = renderPanel({ bottomInset: 65 });
    expect(getComputedStyle(scrollArea(container)).paddingBottom).toBe("65px");
  });

  it("keeps a default room when no footer height is given", () => {
    const { container } = renderPanel();
    expect(
      parseFloat(getComputedStyle(scrollArea(container)).paddingBottom),
    ).toBeGreaterThanOrEqual(65);
  });
});
