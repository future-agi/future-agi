// The New task suite dialog's Create sends the kind, the environment and the
// suite's standard columns to the blank-grid create route, with no rows.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import NewTaskSuiteDialog from "../NewTaskSuiteDialog";

const post = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { post },
  endpoints: { develop: { createDatasetManually: "/create-manually/" } },
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/AddData/addDataStore", () => ({
  openAddData: vi.fn(),
}));
vi.mock("../V1PreviewLine", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  post.mockReset();
  setLaunchOverrideForTest(null);
});

function renderDialog() {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <NewTaskSuiteDialog open onClose={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

describe("New task suite: create request", () => {
  it("sends the kind, the environment and the standard columns", async () => {
    // ManuallyCreateDatasetView (model_hub/views/develop_dataset.py).
    post.mockResolvedValue({
      data: {
        status: true,
        result: {
          message: "Dataset created successfully",
          dataset_id: "d1",
          rows_created: 0,
          columns_created: 9,
        },
      },
    });
    renderDialog();

    fireEvent.change(screen.getByTestId("task-suite-name"), {
      target: { value: "Refund tasks" },
    });
    fireEvent.change(screen.getByTestId("task-suite-image"), {
      target: { value: "registry.example/shop:1.0" },
    });
    fireEvent.click(screen.getByTestId("task-suite-create"));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/create-manually/");
    expect(body).toMatchObject({
      dataset_name: "Refund tasks",
      kind: "task_suite",
      number_of_rows: 0,
      environment: { image: "registry.example/shop:1.0" },
    });
    expect(body.columns.map((c) => c.name)).toEqual([
      "title",
      "instruction",
      "customer_goal",
      "order_id",
      "start_state",
      "checks",
      "category",
      "difficulty",
      "allowed_tools",
    ]);
    expect(body.number_of_columns).toBe(body.columns.length);
  });
});

// Sessions and A file add their tasks in the Add-data sheet, which no layout
// of this release mounts: the promised second step would never open.
describe("New task suite: Start from", () => {
  const starts = () =>
    screen
      .getAllByRole("radio")
      .map((el) => el.getAttribute("data-testid"))
      .filter(Boolean);

  it("a hosted build starts a suite empty only", () => {
    setLaunchOverrideForTest({ launch: true });
    renderDialog();
    expect(starts()).toEqual(["task-suite-start-empty"]);
    expect(screen.getByTestId("task-suite-create")).toHaveTextContent(
      /^Create$/,
    );
  });

  it("offers the other starts once the sheet is claimed", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: ["dataset.fromProduction"],
    });
    renderDialog();
    expect(starts()).toEqual([
      "task-suite-start-empty",
      "task-suite-start-sessions",
      "task-suite-start-file",
    ]);
  });
});
