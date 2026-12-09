/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ readPage: vi.fn() }));

vi.mock("src/api/project/observe-project-list", () => ({
  readObserveProjectPage: mocks.readPage,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), delete: vi.fn() },
  endpoints: {
    project: {
      projectExperimentList: "/projects",
      deleteObservePrototype: "/projects/delete",
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn(), closeSnackbar: vi.fn() }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../ObserveListView", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ObserveListStub() {
      return <div>Project list</div>;
    }),
  };
});
vi.mock("../ExperimentListView", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ExperimentListStub() {
      return <div>Prototype list</div>;
    }),
  };
});
vi.mock("../RightSection/ProjectRightSection", () => ({
  default: () => (
    <div>
      <button type="button">View Docs</button>
      <button type="button">Add Project</button>
    </div>
  ),
}));
vi.mock("../context/ProjectObserveContextProvider", () => ({
  default: ({ children }) => children,
}));
vi.mock("../context/ProjectExperimentContextProvider", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("../common", () => ({
  PROJECT_FILTER_PROPERTIES: [],
  PROJECT_FILTER_DEFAULT_OPERATORS: {},
  PROJECT_FILTER_DEFAULT_ROW: {},
  projectOperatorFilter: () => true,
}));

import ProjectWrapperView from "../ProjectWrapperView";

let client;

beforeEach(() => {
  mocks.readPage.mockReset();
  mocks.readPage.mockResolvedValue({
    rows: [{ id: "p1", name: "Project 1" }],
    totalRows: 1,
    totalPages: 1,
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("ProjectWrapperView list toolbar on a phone (OME-146 observe 01)", () => {
  it("lets the toolbar and its search group wrap so Filter, View Docs and Add Project stay on screen", async () => {
    renderWithRouter(
      <QueryClientProvider client={client}>
        <ProjectWrapperView />
      </QueryClientProvider>,
      { route: "/dashboard/observe" },
    );

    await screen.findByText("Project list");
    const filter = screen.getByRole("button", { name: "Filter" });
    const searchGroup = filter.parentElement;
    const toolbar = searchGroup.parentElement;

    // The toolbar row holds the search group and the right-side actions.
    expect(toolbar).toContainElement(
      screen.getByRole("button", { name: "View Docs" }),
    );
    expect(toolbar).toContainElement(
      screen.getByRole("button", { name: "Add Project" }),
    );

    // Without wrapping, the 390 px row is wider than the screen and the
    // right-side actions are pushed past the edge.
    expect(getComputedStyle(toolbar).flexWrap).toBe("wrap");
    expect(getComputedStyle(searchGroup).flexWrap).toBe("wrap");
  });
});
