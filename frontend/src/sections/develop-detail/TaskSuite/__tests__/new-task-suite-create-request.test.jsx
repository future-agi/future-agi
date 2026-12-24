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
import { openAddData } from "src/sections/common/AddData/addDataStore";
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
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  post.mockReset();
  openAddData.mockReset();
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

// Sessions and A file add their tasks in the Add-data sheet, which the
// dashboard layout mounts.
describe("New task suite: Start from", () => {
  const starts = () =>
    screen
      .getAllByRole("radio")
      .map((el) => el.getAttribute("data-testid"))
      .filter(Boolean);
  const fill = () => {
    fireEvent.change(screen.getByTestId("task-suite-name"), {
      target: { value: "Refund tasks" },
    });
    fireEvent.change(screen.getByTestId("task-suite-image"), {
      target: { value: "registry.example/shop:1.0" },
    });
  };

  it("a hosted build offers every start", () => {
    setLaunchOverrideForTest({ launch: true });
    renderDialog();
    expect(starts()).toEqual([
      "task-suite-start-empty",
      "task-suite-start-sessions",
      "task-suite-start-file",
    ]);
  });

  it.each(["sessions", "file"])(
    "creates the suite, then opens the %s step on it",
    async (kind) => {
      post.mockResolvedValue({
        data: { status: true, result: { dataset_id: "d1", rows_created: 0 } },
      });
      renderDialog();
      fill();
      fireEvent.click(screen.getByTestId(`task-suite-start-${kind}`));
      // The line under the form says what the second step really does.
      expect(screen.getByText(/added to the suite/)).toBeInTheDocument();
      expect(screen.queryByText(/pending changes/)).toBeNull();
      fireEvent.click(screen.getByTestId("task-suite-create"));
      await waitFor(() =>
        expect(openAddData).toHaveBeenCalledWith({
          source: { kind },
          target: { dataset_id: "d1" },
          shape: "task",
        }),
      );
    },
  );

  it("opens no second step for an empty suite or a refused create", async () => {
    post.mockRejectedValue({ statusCode: 400, result: "Name taken" });
    renderDialog();
    fill();
    fireEvent.click(screen.getByTestId("task-suite-start-sessions"));
    fireEvent.click(screen.getByTestId("task-suite-create"));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByTestId("task-suite-create")).toBeEnabled(),
    );
    expect(openAddData).not.toHaveBeenCalled();
  });

  it("previews the suite from the form, without asking the server", () => {
    renderDialog();
    fill();
    expect(screen.getByTestId("task-suite-v1-preview")).toHaveTextContent(
      'Creates "Refund tasks" · 0 rows · 9 columns',
    );
    expect(screen.queryByText(/Preview unavailable/)).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });
});
