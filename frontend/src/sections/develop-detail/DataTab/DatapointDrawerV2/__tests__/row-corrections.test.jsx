import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import RowFieldsTab from "../RowFieldsTab";
import { buildRowModel, withEdits } from "../rowModel";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({}),
}));
vi.mock("src/sections/common/Collab/FieldCollabMenu", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("src/sections/common/ux/toast", () => ({
  default: vi.fn(),
  notify: vi.fn(),
}));

const column = {
  id: "column-one",
  name: "answer",
  origin_type: "OTHERS",
  data_type: "text",
  role: "expected",
};
const row = {
  row_id: "row-one",
  [column.id]: { cell_id: "cell-one", cell_value: "Original answer" },
};
const edit = {
  canEdit: false,
  editingId: null,
  start: vi.fn(),
  revert: vi.fn(),
  metaKey: "__row_metadata__",
};
const mount = ({ asOf = false, savedRow = row, edited = false } = {}) => {
  const model = withEdits(buildRowModel([column], savedRow));
  if (edited) model.expected[0].edited = true;
  return renderWithRouter(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={
            <RowFieldsTab
              model={model}
              row={savedRow}
              view={{ mode: "formatted", diffOn: false, asOf }}
              edit={edit}
            />
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: "/dashboard/develop/dataset-one?row=row-one" },
  );
};
beforeEach(() => {
  vi.clearAllMocks();
  setLaunchOverrideForTest({
    showUnreleased: false,
    launch: true,
    madeReal: ["dataset.collab.corrections"],
  });
  axios.post.mockResolvedValue({ data: { result: { id: "proposal" } } });
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

it("lets a dataset reader propose from a real row field through the existing editor and transport", async () => {
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Suggest correction" }));
  const editor = within(screen.getByTestId("correct-expected"));
  expect(editor.getByRole("textbox", { name: "Corrected answer" }).value).toBe(
    "Original answer",
  );
  expect(
    editor.getByRole("button", { name: "Suggest correction" }),
  ).toBeDisabled();
  fireEvent.change(editor.getByRole("textbox", { name: "Corrected answer" }), {
    target: { value: "  Exact correction\n" },
  });
  fireEvent.change(
    editor.getByRole("textbox", { name: /Reason for correction/ }),
    { target: { value: "Reference agrees" } },
  );
  fireEvent.click(editor.getByRole("button", { name: "Suggest correction" }));
  await waitFor(() =>
    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/datasets/dataset-one/corrections/",
      {
        row_id: "row-one",
        column_id: "column-one",
        value: "  Exact correction\n",
        reason: "Reference agrees",
      },
    ),
  );
  await waitFor(() =>
    expect(screen.queryByTestId("correct-expected")).toBeNull(),
  );
  expect(axios.patch).not.toHaveBeenCalled();
  expect(edit.start).not.toHaveBeenCalled();
  expect(row[column.id].cell_value).toBe("Original answer");
});

it.each([
  { asOf: true },
  { savedRow: { row_id: "new-row" } },
  { edited: true },
])(
  "does not propose from historical, unsaved or locally edited fields: %j",
  (options) => {
    mount(options);
    expect(
      screen.queryByRole("button", { name: "Suggest correction" }),
    ).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  },
);

it("keeps the row entry point hidden without the launch claim while unreleased parts are hidden", () => {
  setLaunchOverrideForTest({
    launch: true,
    madeReal: [],
    showUnreleased: false,
  });
  mount();
  expect(
    screen.queryByRole("button", { name: "Suggest correction" }),
  ).toBeNull();
  expect(axios.post).not.toHaveBeenCalled();
});

it("offers the row entry point without a claim while unreleased parts are shown", () => {
  setLaunchOverrideForTest({
    launch: true,
    madeReal: [],
    showUnreleased: true,
  });
  mount();
  expect(
    screen.getByRole("button", { name: "Suggest correction" }),
  ).toBeTruthy();
});

it("keeps the draft when the scoped endpoint refuses the proposal", async () => {
  axios.post.mockRejectedValue({ result: "Dataset not found" });
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Suggest correction" }));
  const editor = within(screen.getByTestId("correct-expected"));
  fireEvent.change(editor.getByRole("textbox", { name: "Corrected answer" }), {
    target: { value: "Correction" },
  });
  fireEvent.change(
    editor.getByRole("textbox", { name: /Reason for correction/ }),
    { target: { value: "Reference" } },
  );
  fireEvent.click(editor.getByRole("button", { name: "Suggest correction" }));
  await waitFor(() =>
    expect(
      editor.getByRole("button", { name: "Suggest correction" }),
    ).not.toBeDisabled(),
  );
  expect(editor.getByRole("textbox", { name: "Corrected answer" }).value).toBe(
    "Correction",
  );
});
