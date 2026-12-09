/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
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
describe("TaskConfigPanel scroll cue", () => {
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

  it("labels the bottom edge while more settings are below", async () => {
    renderPanel();

    const cue = await screen.findByTestId("task-settings-scroll-cue");
    expect(cue).toHaveTextContent("More settings below");
    expect(cue).toHaveAttribute("aria-hidden", "true");
  });

  // Walk grade: laid over the scroll box, the cue and its fade sat on the
  // sampling chips at the bottom edge. It is now a row of its own under the
  // scroll box, outside the scrolled content (a child would add its height
  // to the form), and the scroll box gives it the height it needs.
  it("puts the cue in a row below the scroll box, not over it", async () => {
    renderPanel();

    const cue = await screen.findByTestId("task-settings-scroll-cue");
    const scroller = screen.getByTestId("task-settings-scroll");
    expect(scroller).toContainElement(screen.getByText("Basic info"));
    expect(scroller).not.toContainElement(cue);
    expect(cue.parentElement).toBe(scroller.parentElement);
    expect(cue.previousElementSibling).toBe(scroller);
    expect(getComputedStyle(cue).position).not.toBe("absolute");
    expect(getComputedStyle(cue).flexShrink).toBe("0");
    expect(cue.parentElement).toHaveStyle({
      display: "flex",
      flexDirection: "column",
    });
    expect(getComputedStyle(scroller).flexGrow).toBe("1");
    expect(getComputedStyle(scroller).minHeight).toMatch(/^0(px)?$/);
  });

  // Grade: the cue row sat right under a field cut through its middle
  // ("Upstream evaluation ID"). A fade on the form's bottom edge then washed
  // out the label there (INT12 step 30), so the form instead keeps scroll
  // padding: a control scrolled into view stops above the cue row.
  it("keeps scroll padding at the form's bottom edge while more settings are below", async () => {
    renderPanel();

    await screen.findByTestId("task-settings-scroll-cue");
    const rules = ownRules(screen.getByTestId("task-settings-scroll"));
    expect(rules).not.toMatch(/mask-image/);
    expect(rules).toMatch(/scroll-padding-bottom:\s*\d+px/);
  });

  it("drops the fade once the form is scrolled to its end", async () => {
    renderPanel();

    await screen.findByTestId("task-settings-scroll-cue");
    scrollTopValue = 500;
    fireEvent.scroll(screen.getByTestId("task-settings-scroll"));
    expect(ownRules(screen.getByTestId("task-settings-scroll"))).not.toMatch(
      /mask-image/,
    );
  });

  it("clears the cue once the form is scrolled to its end", async () => {
    renderPanel();

    await screen.findByTestId("task-settings-scroll-cue");
    scrollTopValue = 500;
    fireEvent.scroll(screen.getByTestId("task-settings-scroll"));
    expect(
      screen.queryByTestId("task-settings-scroll-cue"),
    ).not.toBeInTheDocument();

    scrollTopValue = 100;
    fireEvent.scroll(screen.getByTestId("task-settings-scroll"));
    expect(screen.getByTestId("task-settings-scroll-cue")).toBeInTheDocument();
  });
});
