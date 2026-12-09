import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import SelectProject from "src/sections/alerts/component/SelectProject";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/common", async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectList: () => ({
    data: [
      { id: "project-1", name: "Support Bot" },
      { id: "project-2", name: "Search Assistant" },
      ...Array.from({ length: 18 }, (_, index) => ({
        id: `project-${index + 3}`,
        name: `Sample project ${index + 3}`,
      })),
    ],
    isLoading: false,
  }),
}));

let queryClient;

afterEach(() => {
  cleanup();
  queryClient?.clear();
  window.matchMedia.mockReset();
  vi.restoreAllMocks();
});

function renderAt(width, element) {
  window.matchMedia.mockImplementation((media) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(media),
    media,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>{element}</QueryClientProvider>,
  );
}

function renderProject() {
  const onClose = vi.fn();
  const onChange = vi.fn();
  const onAction = vi.fn();
  renderAt(
    1440,
    <SelectProject
      open
      value="project-1"
      onClose={onClose}
      onChange={onChange}
      onAction={onAction}
    />,
  );
  return { onClose, onChange, onAction };
}

it.each([false, true])(
  "closes the Project menu after Tab (Shift: %s)",
  async (shift) => {
    const user = userEvent.setup();
    renderProject();
    const project = screen.getByLabelText("Project");
    await user.click(project);
    expect(screen.getByText("Search Assistant")).toBeVisible();
    await user.tab({ shift });
    expect(project).not.toHaveFocus();
    expect(screen.queryByText("Search Assistant")).not.toBeInTheDocument();
  },
);

it("closes the Project menu before Escape can dismiss its dialog", async () => {
  const user = userEvent.setup();
  const { onClose, onChange } = renderProject();
  const project = screen.getByLabelText("Project");
  await user.click(project);
  expect(screen.getByText("Search Assistant")).toBeVisible();
  await user.keyboard("{Escape}");
  expect(screen.queryByText("Search Assistant")).not.toBeInTheDocument();
  expect(onClose).not.toHaveBeenCalled();
  expect(onChange).not.toHaveBeenCalled();
  expect(project).toHaveFocus();
  expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();

  await user.keyboard("{Escape}");
  expect(onClose).toHaveBeenCalledOnce();
});

it("selects the chosen Project's name on reopen so typing searches afresh", async () => {
  const user = userEvent.setup();
  renderProject();
  const project = screen.getByLabelText("Project");
  await user.click(project);
  await user.tab();
  await user.click(project);
  await user.keyboard("Search");
  expect(project).toHaveValue("Search");
  expect(screen.getByText("Search Assistant")).toBeVisible();
});

it("dismisses a long Project list and advances with the selected project on Next", async () => {
  const user = userEvent.setup();
  const { onAction, onChange } = renderProject();
  const project = screen.getByLabelText("Project");
  const next = screen.getByRole("button", { name: "Next" });
  await user.click(project);
  expect(screen.getAllByRole("option")).toHaveLength(20);

  await user.pointer({ keys: "[MouseLeft>]", target: next });
  expect(next).toHaveFocus();
  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();

  await user.pointer({ keys: "[/MouseLeft]", target: next });
  expect(onAction).toHaveBeenCalledOnce();
  expect(onChange).not.toHaveBeenCalled();
  expect(project).toHaveValue("Support Bot");
});
