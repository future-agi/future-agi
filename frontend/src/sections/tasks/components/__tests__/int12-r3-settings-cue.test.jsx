// Step 30 (INT12 r3): in the task form, the label at the bottom edge of the
// settings ("Evaluation work") was washed out by a fade while the "More
// settings below" row sat under it, so the line looked laid over the label.
// The form no longer fades its bottom edge; the cue is its own row under the
// scroll box, and the form keeps scroll padding taller than that row, so a
// label scrolled or focused into view stops above it.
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

vi.mock("../TaskProjectField", () => ({
  default: () => <div data-testid="project-select">Project</div>,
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

// The declarations of the element's own generated class rules, read from the
// page's style tags (jsdom drops properties it does not know, mask-image too).
const ownRules = (element) => {
  const css = Array.from(document.querySelectorAll("style"))
    .map((tag) => tag.textContent)
    .join("\n");
  return Array.from(element.classList)
    .flatMap((name) =>
      css
        .split(`.${name}{`)
        .slice(1)
        .map((part) => part.split("}")[0]),
    )
    .join(";");
};

const Harness = () => {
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
      mode="create"
      control={control}
      setValue={setValue}
      getValues={getValues}
    />
  );
};

const renderPanel = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Harness />
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

// Walk grade: the form ended at the footer with the sampling chips cut in
// half and nothing saying the form went on below. jsdom has no layout, so
// every element reports a 900px tall content area in a 400px tall box.
describe("task settings bottom edge", () => {
  let scrollTopValue;

  beforeEach(() => {
    scrollTopValue = 0;
    axiosGetMock.mockReset();
    axiosGetMock.mockResolvedValue(projectList([]));
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get: () => 900,
    });
    Object.defineProperty(HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get: () => 400,
    });
    Object.defineProperty(HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get: () => scrollTopValue,
      set: () => {},
    });
  });

  afterEach(() => {
    delete HTMLElement.prototype.scrollHeight;
    delete HTMLElement.prototype.clientHeight;
    delete HTMLElement.prototype.scrollTop;
  });
  it("keeps the label at the bottom edge fully readable while more is below", async () => {
    renderPanel();

    await screen.findByTestId("task-settings-scroll-cue");
    const rules = ownRules(screen.getByTestId("task-settings-scroll"));
    expect(rules).not.toMatch(/mask-image/);
  });

  it("stops a scrolled or focused label above the cue row", async () => {
    renderPanel();

    await screen.findByTestId("task-settings-scroll-cue");
    const rules = ownRules(screen.getByTestId("task-settings-scroll"));
    const scrollPad = rules.match(/scroll-padding-bottom:\s*(\d+)px/);
    expect(scrollPad).not.toBeNull();
    expect(Number(scrollPad[1])).toBeGreaterThanOrEqual(28 + 8);
  });
});
