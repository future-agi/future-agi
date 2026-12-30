// The files page of a knowledge base: a deleted file leaves the selection,
// and one built from a dataset says so instead of "No Rows To Show".
import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import axios from "src/utils/axios";
import SheetTableView from "../sheet-table-view";
import { useRememberDatasetSource } from "../../datasetSource";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../knowledge-cells", () => ({
  TitleCell: ({ value }) => <span>{value}</span>, // eslint-disable-line react/prop-types
}));
vi.mock("../download-file-cell", () => ({ default: () => null }));

const files = [
  { id: "f1", name: "a.txt", status: "Completed", file_size: 10 },
  { id: "f2", name: "b.md", status: "Completed", file_size: 10 },
];
const answer = (rows, status = "Completed") =>
  axios.post.mockResolvedValue({
    data: { result: { table_data: rows, total_rows: rows.length, status } },
  });

const gridRef = { current: null };
let selected;
function Page({ status = "Completed", search = "" }) {
  const [rows, setRows] = React.useState([]);
  selected = rows;
  return (
    <SheetTableView
      ref={gridRef}
      knowledgeId="kb-1"
      debouncedSearchQuery={search}
      status={status}
      totalRows={2}
      selectedAll={false}
      setSelectedFiles={setRows}
      setSelectedAll={() => {}}
      setSelectedAllFileIds={() => {}}
      setExcludingIds={() => {}}
      setLastUpdatedDate={() => {}}
      setStatus={() => {}}
      setIsFetchingData={() => {}}
      setTotalRows={() => {}}
    />
  );
}
Page.propTypes = { status: PropTypes.string, search: PropTypes.string };
const Signed = ({ children }) => (
  <AuthContext.Provider value={{ user: { id: "u1" }, authenticated: true }}>
    {children}
  </AuthContext.Provider>
);
Signed.propTypes = { children: PropTypes.node };
function Remember() {
  const remember = useRememberDatasetSource();
  return (
    <button onClick={() => remember("kb-1", { id: "ds-1", name: "Support" })}>
      remember
    </button>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  gridRef.current = null;
});

describe("knowledge base files", () => {
  it("leaves nothing selected once a delete cleared the grid's selection", async () => {
    answer(files);
    render(<Page />);
    await waitFor(() =>
      expect(gridRef.current?.api?.getRowNode("f1")?.data).toBeTruthy(),
    );
    const { api } = gridRef.current;
    act(() => api.getRowNode("f1").setSelected(true));
    await waitFor(() => expect(selected.map((f) => f.id)).toEqual(["f1"]));

    // What the page does after DELETE: the grid reports the deselection later.
    await act(async () => {
      api.deselectAll();
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(selected).toEqual([]);
  });

  it("names the dataset it was built from and says its rows are indexed", async () => {
    answer([]);
    render(
      <Signed>
        <Remember />
      </Signed>,
    );
    fireEvent.click(screen.getByText("remember"));
    render(
      <Signed>
        <Page />
      </Signed>,
    );
    const page = await screen.findByTestId("kb-no-files");
    expect(page).toHaveTextContent("Built from the dataset Support");
    expect(page).toHaveTextContent("Its rows are indexed and ready to search.");
    // The grid's own "No Rows To Show" once showed through this text.
    expect(document.querySelector(".ag-root-wrapper")).not.toBeVisible();
    await act(() => new Promise((resolve) => setTimeout(resolve, 150)));
    expect(document.body).not.toHaveTextContent("No Rows To Show");
    expect(screen.getByRole("link", { name: "Support" })).toHaveAttribute(
      "href",
      "/dashboard/develop/ds-1",
    );
  });

  it("explains an empty list when the dataset is not known here", async () => {
    answer([]);
    render(<Page status="Processing" />);
    const page = await screen.findByTestId("kb-no-files");
    expect(page).toHaveTextContent("No files in this knowledge base");
    expect(page).toHaveTextContent("which are not listed as files");
    expect(page).toHaveTextContent("Indexing");
  });

  it("does not call a search that finds nothing an empty knowledge base", async () => {
    answer([]);
    render(<Page search="zzz" />);
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByTestId("kb-no-files")).toBeNull();
  });
});
