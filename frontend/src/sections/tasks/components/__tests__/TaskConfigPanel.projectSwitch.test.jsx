/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { useController, useForm } from "react-hook-form";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

vi.mock("../TaskProjectField", () => ({
  default: ({ control, options, onChange, disabled }) => {
    const { field } = useController({ control, name: "project" });
    return (
      <select
        aria-label="Project"
        disabled={Boolean(disabled)}
        value={field.value || ""}
        onChange={(event) => {
          const nextValue = event.target.value;
          onChange(nextValue);
          field.onChange(nextValue);
        }}
      >
        <option value="">Choose a project</option>
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    );
  },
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
  default: ({
    open,
    title,
    subTitle,
    onSubmit,
    onCancelBtn,
    actionBtnTitle = "Confirm",
    cancelBtnTitle = "Cancel",
  }) => {
    if (!open) return null;
    return (
      <div role="dialog" aria-label={title}>
        <h2>{title}</h2>
        <p>{subTitle}</p>
        <button type="button" onClick={onCancelBtn}>
          {cancelBtnTitle}
        </button>
        <button type="button" onClick={onSubmit}>
          {actionBtnTitle}
        </button>
      </div>
    );
  },
}));
vi.mock("src/components/tabs/tabs", () => ({
  SegmentedTabs: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/components/ComplexFilter/FilterErrorBoundary", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const SAMPLE_EVAL_FILTER = {
  column_id: "11111111-1111-1111-1111-111111111111",
  filter_config: {
    col_type: "EVAL_METRIC",
    filter_type: "number",
    filter_op: "greater_than",
    filter_value: 0,
  },
};

const projectList = (projects) => ({ data: { result: { projects } } });

const Harness = ({ initialFilters, getValuesRef }) => {
  const { control, setValue, getValues } = useForm({
    defaultValues: {
      name: "",
      project: "A",
      rowType: "spans",
      filters: initialFilters,
      evalsDetails: [],
    },
  });
  getValuesRef.current = getValues;
  return (
    <TaskConfigPanel
      mode="create"
      control={control}
      setValue={setValue}
      getValues={getValues}
    />
  );
};

const renderPanel = ({ initialFilters = [SAMPLE_EVAL_FILTER] } = {}) => {
  const getValuesRef = { current: null };
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Harness initialFilters={initialFilters} getValuesRef={getValuesRef} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...rendered, getValues: () => getValuesRef.current() };
};

describe("TaskConfigPanel project switch clears filters", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue(
      projectList([
        { id: "A", name: "Project A" },
        { id: "B", name: "Project B" },
      ]),
    );
  });

  it("opens Switch project? when filters exist and clears filters on Confirm", async () => {
    const { getValues } = renderPanel({
      initialFilters: [SAMPLE_EVAL_FILTER],
    });

    await screen.findByRole("option", { name: "Project B" });
    fireEvent.change(screen.getByLabelText("Project"), {
      target: { value: "B" },
    });

    expect(
      screen.getByRole("dialog", { name: "Switch project?" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Switching the project will remove the evaluations and filters you've added to this task.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

    expect(
      screen.queryByRole("dialog", { name: "Switch project?" }),
    ).not.toBeInTheDocument();
    expect(getValues().project).toBe("B");
    expect(getValues().filters).toEqual([]);
  });

  it("restores the previous project and keeps filters on Cancel", async () => {
    const { getValues } = renderPanel({
      initialFilters: [SAMPLE_EVAL_FILTER],
    });

    await screen.findByRole("option", { name: "Project B" });
    fireEvent.change(screen.getByLabelText("Project"), {
      target: { value: "B" },
    });

    expect(
      screen.getByRole("dialog", { name: "Switch project?" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(
      screen.queryByRole("dialog", { name: "Switch project?" }),
    ).not.toBeInTheDocument();
    expect(getValues().project).toBe("A");
    expect(getValues().filters).toEqual([SAMPLE_EVAL_FILTER]);
  });

  it("switches project without a dialog when no filters or evals exist", async () => {
    const { getValues } = renderPanel({ initialFilters: [] });

    await screen.findByRole("option", { name: "Project B" });
    fireEvent.change(screen.getByLabelText("Project"), {
      target: { value: "B" },
    });

    expect(
      screen.queryByRole("dialog", { name: "Switch project?" }),
    ).not.toBeInTheDocument();
    expect(getValues().project).toBe("B");
    expect(getValues().filters).toEqual([]);
  });
});
