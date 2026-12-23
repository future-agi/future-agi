/* eslint-disable react/prop-types */
// The preview route reads the first three rows and answers 500 when one of
// them lacks the key; the create route marks only those rows as failed.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn(), gridApi: null }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("../PathInput", () => ({
  default: ({ value, onChange }) => (
    <input
      aria-label="Path"
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  ),
}));

import ColumnFromPathDialog from "../ColumnFromPathDialog";
import { useColumnFromPathStore } from "../columnFromPathStore";

const DATASET = "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11";
const COLUMN = "5d0f3c1e-7a55-4b52-8d6e-0a6a5b2f9c10";

// GeneralMethods.internal_server_error_response → build_error_envelope
// (futureagi/tfc/utils/api_errors.py).
const message = "Unable to preview dataset operations. Please try again.";
const previewError = {
  response: {
    status: 500,
    data: {
      status: false,
      type: "server_error",
      code: "server_error",
      detail: message,
      message,
      error: message,
      result: message,
    },
  },
};

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
  // GetJsonColumnSchemaView: {column id: {name, keys, sample}}.
  http.get.mockResolvedValue({
    data: {
      status: true,
      result: {
        [COLUMN]: { name: "metadata", keys: ["customer"], sample: {} },
      },
    },
  });
  http.post.mockImplementation((url) =>
    url.includes("preview")
      ? Promise.reject(previewError)
      : Promise.resolve({
          data: {
            status: true,
            // DynamicColumnCreateResultSerializer.
            result: {
              message: "New column created successfully",
              new_column_id: "c8a1f2de-2f86-4a3b-9c1a-7f7a0b8d5e21",
              new_column_name: "tier",
            },
          },
        }),
  );
});

afterEach(() => {
  act(() => useColumnFromPathStore.getState().close());
  cleanup();
});

function openWith(path) {
  render(<ColumnFromPathDialog datasetId={DATASET} />);
  act(() =>
    useColumnFromPathStore.getState().openFor({
      datasetId: DATASET,
      columnId: COLUMN,
      columnName: "metadata",
      path,
    }),
  );
}

describe("Column from path when the preview fails", () => {
  it("says so and still adds the column", async () => {
    openWith("metadata.customer.tier");

    await screen.findByText(/The first rows can't be read with this path/);
    const add = screen.getByRole("button", { name: "Add column" });
    expect(add).toBeEnabled();
    fireEvent.click(add);

    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(2));
    expect(http.post.mock.calls[1][1]).toEqual({
      column_id: COLUMN,
      json_key: "customer.tier",
      new_column_name: "metadata.customer.tier",
      concurrency: 1,
    });
  });

  it("refuses a list item, which the server never finds", async () => {
    openWith("metadata.items[0].name");

    await screen.findByText(/List items such as \[0\] can't become a column/);
    expect(screen.getByRole("button", { name: "Add column" })).toBeDisabled();
    expect(http.post).not.toHaveBeenCalled();
  });
});
