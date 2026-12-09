/* eslint-disable react/prop-types */
// The Tracing list's one-line purpose ("Send traces from your agents ...")
// is the first-run line: it belongs on the empty page, not above a list of
// projects the user already sends traces to.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
} from "@tanstack/react-query";

const listState = vi.hoisted(() => ({ firstRun: false }));

const mocks = vi.hoisted(() => ({
  readPage: vi.fn(),
  get: vi.fn(),
  del: vi.fn(),
}));

vi.mock("src/api/project/observe-project-list", () => ({
  readObserveProjectPage: mocks.readPage,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, delete: mocks.del },
  endpoints: {
    project: {
      projectExperimentList: "/model-hub/projects/",
      deleteObservePrototype: "/tracer/project/",
    },
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn(), closeSnackbar: vi.fn() }),
}));

vi.mock("react-helmet-async", async (importOriginal) => ({
  ...(await importOriginal()),
  Helmet: () => null,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("./NewProject/NewObserve", () => ({
  default: () => <div>Setup instructions</div>,
}));
vi.mock("./NewProject/NewExperiment", () => ({
  default: () => <div>Prototype setup</div>,
}));

vi.mock("./ObserveListView", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ObserveListStub({ onFirstRunChange }) {
      const { useEffect } = React;
      useEffect(() => {
        onFirstRunChange?.(listState.firstRun);
      }, [onFirstRunChange]);
      return <div>Project list</div>;
    }),
  };
});
vi.mock("./ExperimentListView", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ExperimentListStub() {
      return <div>Prototype list</div>;
    }),
  };
});

vi.mock("./context/ProjectObserveContextProvider", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("./context/ProjectExperimentContextProvider", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("./RightSection/ProjectRightSection", () => ({
  default: () => null,
}));
vi.mock("../projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("./common", () => ({
  PROJECT_FILTER_PROPERTIES: [],
  PROJECT_FILTER_DEFAULT_OPERATORS: {},
  PROJECT_FILTER_DEFAULT_ROW: {},
  projectOperatorFilter: () => true,
}));

import ProjectWrapperView from "./ProjectWrapperView";

const PURPOSE =
  "Send traces from your agents to inspect every step, debug failures and track cost and latency.";

const page = (count) => {
  const rows = Array.from({ length: count }, (_, i) => ({
    id: `p${i + 1}`,
    name: `Project ${i + 1}`,
  }));
  return { rows, totalRows: count, totalPages: count > 0 ? 1 : 0 };
};

let client;

const tick = async (ms = 1) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};

const renderAt = (route) =>
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[route]}>
        <ProjectWrapperView />
      </MemoryRouter>
    </QueryClientProvider>,
  );

beforeEach(() => {
  vi.useFakeTimers();
  listState.firstRun = false;
  mocks.readPage.mockReset();
  mocks.get.mockReset();
  focusManager.setFocused(true);
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  focusManager.setFocused(undefined);
  vi.useRealTimers();
});

describe("Tracing list subtitle", () => {
  it("leaves the first-run subtitle off a list that has projects", async () => {
    mocks.readPage.mockResolvedValue(page(3));

    renderAt("/dashboard/observe");
    await tick();

    expect(screen.getByText("Project list")).toBeInTheDocument();
    expect(screen.getByText("Tracing")).toBeInTheDocument();
    expect(screen.queryByText(PURPOSE)).toBeNull();
  });

  it("shows the subtitle on the empty Tracing page", async () => {
    mocks.readPage.mockResolvedValue(page(0));

    renderAt("/dashboard/observe");
    await tick();

    expect(screen.queryByText("Project list")).toBeNull();
    expect(screen.getByText(PURPOSE)).toBeInTheDocument();
  });

  it("shows the subtitle when the list itself reports nothing traced yet", async () => {
    // The wrapper's count saw a project, but the list's own read is empty
    // (the project was deleted in between): the list shows its first-run
    // state, so the first-run line comes back with it.
    listState.firstRun = true;
    mocks.readPage.mockResolvedValue(page(1));

    renderAt("/dashboard/observe");
    await tick();

    expect(screen.getByText("Project list")).toBeInTheDocument();
    expect(screen.getByText(PURPOSE)).toBeInTheDocument();
  });

  it("leaves the tracing subtitle off a Prototype list that has projects", async () => {
    mocks.get.mockResolvedValue({
      data: { result: { projects: [{ id: "e1", name: "Proto 1" }] } },
    });

    renderAt("/dashboard/experiment");
    await tick();

    expect(screen.getByText("Prototype list")).toBeInTheDocument();
    expect(screen.queryByText(PURPOSE)).toBeNull();
  });
});
