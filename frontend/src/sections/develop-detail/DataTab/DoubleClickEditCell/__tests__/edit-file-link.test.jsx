import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { usePdfPreviewStore } from "src/utils/CommonStores/pdfPreviewStore";
import PdfPreviewDrawer from "src/components/PdfPreviewDrawer";
import FileCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/FileCellRenderer";
import { getFileIcon } from "src/sections/knowledge-base/sheet-view/icons";
import { useEditCellStore } from "../../../states";
import { resetCellWriteQueueForTests } from "../../cellWriteQueue";
import DoubleClickEditCell from "../DoubleClickEditCell";

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "ds" }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Values/MediaViewers", async (importOriginal) => ({
  ...(await importOriginal()),
  useFileSize: () => null,
}));
vi.mock("src/components/PdfDocumentPreview", () => ({
  default: () => <div>PDF viewer</div>,
}));

const saved = "https://example.com/guide.pdf";

function renderDocument() {
  vi.stubGlobal("__fileClick", false);
  const post = vi.spyOn(axios, "post").mockResolvedValue({ status: 200 });
  const colDef = { dataType: "document" };
  const file = { cell_value: saved };
  const data = { row_id: "row", file };
  const node = { data };
  const api = {
    getRowNode: vi.fn(() => node),
    refreshCells: vi.fn(),
    refreshServerSide: vi.fn(),
  };
  const view = () => {
    const column = { colId: "file", colDef };
    const params = { api, data, column, colDef, value: file.cell_value };
    return (
      <>
        <FileCellRenderer
          editable
          params={params}
          value={params.value}
          formattedValueReason={() => ""}
          onEditCell={(extra) =>
            useEditCellStore.getState().setEditCell({ ...params, ...extra })
          }
        />
        <DoubleClickEditCell dataset="ds" />
        <PdfPreviewDrawer />
      </>
    );
  };
  const { rerender, container } = render(view());
  return {
    api,
    file,
    post,
    cell: within(container),
    refresh: () => rerender(view()),
  };
}

afterEach(() => {
  cleanup();
  useEditCellStore.setState({ editCell: null });
  usePdfPreviewStore.getState().closePreview();
  resetCellWriteQueueForTests();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function openEditor() {
  fireEvent.click(await screen.findByRole("button", { name: "edit" }));
  return within(await screen.findByRole("dialog"));
}

async function saveLink(url) {
  const editor = await openEditor();
  fireEvent.click(editor.getByRole("button", { name: "Replace" }));
  fireEvent.click(await screen.findByRole("tab", { name: "Link" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Link" }), {
    target: { value: url },
  });
  fireEvent.click(screen.getByRole("button", { name: "Upload" }));
  await editor.findByText(url.split("/").pop());
  fireEvent.click(await editor.findByRole("button", { name: "Save" }));
}

it("keeps the saved PDF in the cell, preview, editor and delete prompt after refusal", async () => {
  const { api, file, post, cell } = renderDocument();
  post.mockRejectedValueOnce({ statusCode: 400 });
  const refused = "https://example.com/none.docx";
  await saveLink(refused);
  await waitFor(() => expect(api.refreshCells).toHaveBeenCalledOnce());
  expect(post.mock.calls[0][1].new_value).toBe(refused);
  expect(file.cell_value).toBe(saved);
  expect(cell.getByText("guide.pdf")).toBeInTheDocument();
  expect(cell.queryByText("none.docx")).toBeNull();

  // Preview is the only unlabeled action in the document cell.
  fireEvent.click(await cell.findByRole("button", { name: "" }));
  expect(await screen.findByText("PDF viewer")).toBeInTheDocument();
  expect(usePdfPreviewStore.getState().openPdfPreviewDrawer).toMatchObject({
    name: "guide.pdf",
    type: "pdf",
    url: saved,
  });
  fireEvent.click(screen.getByTitle("Close"));

  const editor = await openEditor();
  expect(editor.getByText("guide.pdf")).toBeInTheDocument();
  expect(editor.getByText("PDF")).toBeInTheDocument();
  fireEvent.click(editor.getByRole("button", { name: "Delete" }));
  expect(
    await screen.findByText("Are you sure you want to delete guide.pdf?"),
  ).toBeInTheDocument();
  expect(post).toHaveBeenCalledOnce();
});

it("changes the name and icon only when the link write succeeds", async () => {
  const { post, file, cell, refresh } = renderDocument();
  let accept;
  const request = new Promise((resolve) => {
    accept = resolve;
  });
  post.mockReturnValueOnce(request);
  const link = "https://example.com/notes.docx";
  await saveLink(link);
  expect(post.mock.calls[0][1].new_value).toBe(link);
  expect(cell.getByText("guide.pdf")).toBeInTheDocument();
  expect(cell.getByAltText("document icon")).toHaveAttribute(
    "src",
    getFileIcon("pdf"),
  );

  await act(async () => {
    accept({ status: 200 });
  });
  expect(file.cell_value).toBe(link);
  // Check the callback before a grid refresh can rederive both fields.
  expect(cell.getByText("notes.docx")).toBeInTheDocument();
  expect(cell.getByAltText("document icon")).toHaveAttribute(
    "src",
    getFileIcon("docx"),
  );
  refresh();
  const editor = await openEditor();
  expect(editor.getByText("notes.docx")).toBeInTheDocument();
  expect(editor.getByText("DOCX")).toBeInTheDocument();
});

it("discards the link draft if the write throws before it can start", async () => {
  const { api, post } = renderDocument();
  api.getRowNode.mockImplementationOnce(() => {
    throw new Error("Grid unavailable");
  });
  await saveLink("https://example.com/none.docx");
  expect(api.getRowNode).toHaveBeenCalledOnce();
  expect(post).not.toHaveBeenCalled();
  const editor = within(screen.getByRole("dialog"));
  expect(editor.getByText("guide.pdf")).toBeInTheDocument();
  expect(editor.getByText("PDF")).toBeInTheDocument();
  expect(editor.queryByText("none.docx")).toBeNull();
});

it("still clears the document on confirmed deletion", async () => {
  const { api, post, file, refresh, cell } = renderDocument();
  const editor = await openEditor();
  fireEvent.click(editor.getByRole("button", { name: "Delete" }));
  const prompt = await screen.findByRole("dialog", { name: /Delete File/ });
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(within(prompt).getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(api.refreshServerSide).toHaveBeenCalledOnce());
  expect(post).toHaveBeenCalledOnce();
  expect(post.mock.calls[0][1].new_value).toBeNull();
  expect(file.cell_value).toBeNull();
  refresh();
  expect(cell.getByText("Upload file")).toBeInTheDocument();
  expect(cell.queryByText("guide.pdf")).toBeNull();
});
