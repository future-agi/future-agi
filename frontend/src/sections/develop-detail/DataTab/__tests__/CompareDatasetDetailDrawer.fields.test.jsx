import React from "react";
import { act } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "src/utils/test-utils";
import CompareDatasetDetailDrawer from "../CompareDatasetDetailDrawer/CompareDatasetDetailDrawer";

const { get, content } = vi.hoisted(() => ({
  get: vi.fn(),
  content: { props: null },
}));

vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    dataset: {
      getCompareDatasetRow: (compareId, rowId) =>
        `/model-hub/datasets/get-compare-row/${compareId}/${rowId}/`,
    },
  },
}));
vi.mock("src/components/side-drawer", () => ({
  default: ({ open, children }) => (open ? children : null),
}));
vi.mock("../CompareDatasetDetailDrawer/CompareDatasetDetailContent", () => ({
  default: (props) => {
    content.props = props;
    return null;
  },
}));

const rowUrl = (rowId) => `/model-hub/datasets/get-compare-row/cmp-1/${rowId}/`;

// GetCompareDatasetRow answers { table, prev_row_id, next_row_id }.
const rowResponse = (rowId, prev, next) => ({
  data: {
    result: {
      table: [{ row_id: rowId, col: { cell_value: `value-${rowId}` } }],
      prev_row_id: prev,
      next_row_id: next,
    },
  },
});

describe("CompareDatasetDetailDrawer uses the API's snake_case row ids", () => {
  beforeEach(() => {
    content.props = null;
    get.mockReset();
    get.mockImplementation((url) => {
      if (url === rowUrl("r-2"))
        return Promise.resolve(rowResponse("r-2", "r-1", "r-3"));
      if (url === rowUrl("r-3"))
        return Promise.resolve(rowResponse("r-3", "r-2", null));
      if (url === rowUrl("r-1"))
        return Promise.resolve(rowResponse("r-1", null, "r-2"));
      return Promise.reject(new Error(`unexpected ${url}`));
    });
  });

  it("loads the clicked grid row and steps with next_row_id/prev_row_id", async () => {
    render(
      <CompareDatasetDetailDrawer
        open
        onClose={vi.fn()}
        compareId="cmp-1"
        columnConfig={[]}
        row={{ row_id: "r-2", index: 1 }}
      />,
    );

    await waitFor(() =>
      expect(content.props?.row).toEqual({
        row_id: "r-2",
        col: { cell_value: "value-r-2" },
      }),
    );
    expect(get).toHaveBeenCalledWith(rowUrl("r-2"));
    expect(content.props.nextRowId).toBe("r-3");
    expect(content.props.prevRowId).toBe("r-1");

    act(() => content.props.handleFetchNextRow());
    await waitFor(() => expect(content.props?.row?.row_id).toBe("r-3"));
    expect(content.props.nextRowId).toBeNull();
    expect(content.props.prevRowId).toBe("r-2");
  });

  it("does not fetch for a row without the API's row_id", async () => {
    render(
      <CompareDatasetDetailDrawer
        open
        onClose={vi.fn()}
        compareId="cmp-1"
        columnConfig={[]}
        row={{ rowId: "r-2" }}
      />,
    );
    await waitFor(() => expect(content.props).not.toBeNull());
    expect(get).not.toHaveBeenCalledWith(rowUrl("r-2"));
  });
});
