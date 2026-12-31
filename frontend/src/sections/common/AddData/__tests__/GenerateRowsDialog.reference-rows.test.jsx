/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
} from "@testing-library/react";
import { render } from "src/utils/test-utils";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...http } };
});
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isLaunchBuild: () => true,
  isSurfaceShown: () => true,
}));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: ({ value, onChange }) => (
    <input
      aria-label="Model"
      value={value}
      onChange={(event) =>
        onChange({ target: { value: { model_name: event.target.value } } })
      }
    />
  ),
}));

import GenerateRowsDialog, { useGenerateRows } from "../GenerateRowsDialog";

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  http.get.mockResolvedValue({
    data: { status: true, result: { table_data: [] } },
  });
  http.post.mockImplementation((_url, body) =>
    body.estimate_only
      ? Promise.resolve({
          data: {
            status: true,
            // prepare_preview (model_hub/services/dataset_imports.py).
            result: {
              columns: [{ id: "c1", name: "question", data_type: "text" }],
              estimate: null,
              supported_basis: ["description", "rows", "all", "kb"],
            },
          },
        })
      : new Promise(() => {}),
  );
});

afterEach(() => {
  act(() => useGenerateRows.getState().close());
  cleanup();
});

it("says that the default choice reads the first rows, up to 50", async () => {
  render(<GenerateRowsDialog />);
  act(() =>
    useGenerateRows.getState().open({ datasetId: "dataset-1", rowIds: [] }),
  );

  expect(
    screen.getByRole("radio", { name: "the first rows, up to 50" }),
  ).toBeChecked();
  expect(screen.queryByRole("radio", { name: "every row" })).toBeNull();

  fireEvent.change(screen.getByLabelText("Model"), {
    target: { value: "gpt-4o-mini" },
  });
  // The dialog asks the server again only once typing has paused. The button is
  // a new element then: the reason in its tooltip is gone.
  await waitFor(
    () => expect(screen.getByTestId("generate-run")).toBeEnabled(),
    { timeout: 5000 },
  );
  fireEvent.click(screen.getByTestId("generate-run"));

  await waitFor(() =>
    expect(
      http.post.mock.calls.filter(([, body]) => !body.estimate_only),
    ).toHaveLength(1),
  );
  const [, body] = http.post.mock.calls.find(([, b]) => !b.estimate_only);
  expect(body.source.basis).toBe("all");
});
