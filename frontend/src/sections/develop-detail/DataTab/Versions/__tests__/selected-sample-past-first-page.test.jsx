// The sample of a selection is one of its rows, also past the drawer's own
// first rows. The dataset table ignores a filter on row ids (it logs it and
// answers unfiltered rows), as the stub below does.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import axios from "src/utils/axios";
import { ExperimentFormContext } from "src/sections/develop-detail/Experiment/ExperimentFormContext";
import { useSelectedSampleContext } from "../selectedSample";

const TOTAL = 1200;
const all = Array.from({ length: TOTAL }, (_, order) => ({
  row_id: `r${order}`,
  order,
}));

// GetDatasetTableView's answer (develop_dataset.py), the fields read here.
const answer = (page, size) => ({
  data: {
    status: true,
    result: {
      metadata: {
        total_rows: TOTAL,
        total_pages: Math.ceil(TOTAL / size),
        page_size: size,
        current_page_index: page,
      },
      column_config: [],
      table: all.slice(page * size, (page + 1) * size),
    },
  },
});

const context = {
  datasetId: "ds",
  versions: [],
  rows: all.slice(0, 50),
  sampleRow: all[0],
  sampleRowLabel: "Row 1",
  setSampleRowId: () => {},
};

function Wrapper({ children }) {
  const [client] = React.useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <ExperimentFormContext.Provider value={context}>
        {children}
      </ExperimentFormContext.Provider>
    </QueryClientProvider>
  );
}
Wrapper.propTypes = { children: PropTypes.node };

describe("the sample of a selection", () => {
  let get;
  beforeEach(() => {
    get = vi
      .spyOn(axios, "get")
      .mockImplementation(async (_url, { params }) =>
        answer(params.current_page_index, params.page_size),
      );
  });
  afterEach(() => vi.restoreAllMocks());

  it("is the selected row, read from a later page of the table", async () => {
    const { result } = renderHook(
      () => {
        const form = useForm({ defaultValues: { rowIds: ["r700"] } });
        return useSelectedSampleContext(form.control);
      },
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.sampleRow.row_id).toBe("r700"));
    expect(result.current.sampleRowLabel).toBe("Row 701");
    // Found on the second page: the rest of the table is not read.
    expect(get).toHaveBeenCalledTimes(2);
  });
});
