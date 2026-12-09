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

const Harness = ({ projectLocked = false }) => {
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

const findScrollContainer = (start) => {
  let node = start;
  while (node) {
    if (getComputedStyle(node).overflow === "auto") return node;
    node = node.parentElement;
  }
  return null;
};

describe("TaskConfigPanel scroll position", () => {
  const original = Object.getOwnPropertyDescriptor(
    Element.prototype,
    "scrollTop",
  );

  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue(projectList([]));
    // Every element starts scrolled to mid-page until something resets it.
    Object.defineProperty(Element.prototype, "scrollTop", {
      configurable: true,
      get() {
        return this.__top ?? 320;
      },
      set(value) {
        this.__top = value;
      },
    });
  });

  afterEach(() => {
    if (original) {
      Object.defineProperty(Element.prototype, "scrollTop", original);
    } else {
      delete Element.prototype.scrollTop;
    }
  });

  it("opens with the scroll container at the top", () => {
    renderPanel();

    const container = findScrollContainer(screen.getByText("Basic info"));
    expect(container).not.toBeNull();
    expect(container.scrollTop).toBe(0);
  });
});
