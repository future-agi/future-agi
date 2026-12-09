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
vi.mock("src/sections/develop/AddDatasetDrawer/V1PreviewLine", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  post.mockReset();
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
    post.mockResolvedValue({ data: { result: { dataset_id: "d1" } } });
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
