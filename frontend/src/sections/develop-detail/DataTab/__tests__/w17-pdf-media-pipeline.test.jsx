import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";

const { snack, net } = vi.hoisted(() => ({
  snack: vi.fn(),
  net: { post: vi.fn() },
}));

vi.mock("notistack", async (orig) => ({
  ...(await orig()),
  enqueueSnackbar: (...args) => snack(...args),
}));

vi.mock("src/utils/axios", async (orig) => ({
  ...(await orig()),
  default: {
    post: (...args) => net.post(...args),
    get: vi.fn(() => Promise.resolve({ data: {} })),
    put: vi.fn(() => Promise.resolve({ data: {} })),
  },
}));

vi.mock("src/sections/common/Values/MediaViewers", () => ({
  formatBytes: (n) => `${n} B`,
  useFileSize: () => null,
}));

vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: { current: null },
    refreshGrid: vi.fn(),
  }),
}));

import { usePdfPreviewStore } from "src/utils/CommonStores/pdfPreviewStore";
import FileCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/FileCellRenderer";
import ImagesCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/ImagesCellRenderer";
import EditFile from "src/sections/develop-detail/DataTab/DoubleClickEditCell/EditFile";
import ReplaceMediaDialog from "src/sections/develop-detail/DataTab/DoubleClickEditCell/ReplaceMediaDialog";
import AudioWaveformModal from "src/components/custom-audio/AudioPlayerModal";
import FieldEditor from "src/sections/develop-detail/DataTab/DatapointDrawerV2/FieldEditor";
import RowMedia from "src/sections/common/Media/RowMedia";
import {
  getColumnConfig,
  onCellValueChangedWrapper,
} from "src/sections/develop-detail/DataTab/common";
import {
  normalizeDocumentDataUrl,
  toPreviewableDocumentUrl,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/common";
import { useChangeSetStore } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";

beforeEach(() => {
  snack.mockReset();
  net.post.mockReset();
  net.post.mockResolvedValue({ data: {} });
  usePdfPreviewStore.setState({ openPdfPreviewDrawer: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

const renderInDatasetRoute = (element) => {
  window.history.pushState({}, "", "/dashboard/develop/dataset-1");
  return render(
    <Routes>
      <Route path="/dashboard/develop/:dataset" element={element} />
    </Routes>,
  );
};

describe("FileCellRenderer fixes", () => {
  const baseProps = {
    formattedValueReason: () => "",
    valueReason: "",
    onCellValueChanged: vi.fn(),
    onEditCell: vi.fn(),
    params: { data: { row_id: "r1" }, column: { colId: "c1" } },
  };

  it("opens PdfPreviewDrawer on chip click and lets Viewers preview documents", () => {
    const url = "http://localhost:9005/fi-content-dev/documents/ds-1/abc123";
    renderInDatasetRoute(
      <FileCellRenderer
        {...baseProps}
        editable={false}
        value={url}
        valueInfos={{ document_name: "quarterly.docx", document_url: url }}
      />,
    );

    // Displays snake_case document_name instead of raw UUID
    const chipText = screen.getByText("quarterly.docx");
    expect(chipText).toBeInTheDocument();

    // Preview button is available to Viewers while Edit/Delete remain hidden
    expect(screen.getByRole("button", { name: "preview" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "delete" })).toBeNull();

    // Clicking the chip opens PdfPreviewDrawer with resolved docx type
    fireEvent.click(chipText);
    const state = usePdfPreviewStore.getState().openPdfPreviewDrawer;
    expect(state).toMatchObject({
      name: "quarterly.docx",
      type: "docx",
      url,
      isPublic: false,
    });
  });

  it("converts pending data:application/pdf to blob URL for preview and blocks data:text/html", () => {
    const origCreate = URL.createObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:https://app.test/staged-pdf");
    try {
      const pdfData = "data:application/pdf;name=draft.pdf;base64,JVBERi0xLjQ=";
      expect(toPreviewableDocumentUrl(pdfData)).toBe(
        "blob:https://app.test/staged-pdf",
      );
      expect(
        toPreviewableDocumentUrl("data:text/html,<script>alert(1)</script>"),
      ).toBe("");
    } finally {
      URL.createObjectURL = origCreate;
    }
  });

  it("renders Upload file button without dangling htmlFor attribute", () => {
    const { container } = renderInDatasetRoute(
      <FileCellRenderer {...baseProps} editable={true} value="" />,
    );
    const uploadBtn = screen.getByText("Upload file");
    expect(uploadBtn).toBeInTheDocument();
    expect(uploadBtn.tagName).toBe("BUTTON");
    expect(uploadBtn).toHaveAttribute("type", "button");
    expect(container.querySelector('[for="file-upload"]')).toBeNull();
  });

  it("normalizes empty/octet-stream data URI MIME from allowed document extension", () => {
    expect(
      normalizeDocumentDataUrl("data:application/octet-stream;base64,UEsDB", "notes.docx"),
    ).toBe(
      "data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,UEsDB",
    );
    expect(
      normalizeDocumentDataUrl("data:;base64,JVBERi0=", "spec.pdf"),
    ).toBe("data:application/pdf;base64,JVBERi0=");
    expect(
      normalizeDocumentDataUrl("data:application/pdf;base64,JVBERi0=", "spec.pdf"),
    ).toBe("data:application/pdf;base64,JVBERi0=");
  });

  it("does not wipe existing document when FileReader fails with onloadend result=null", async () => {
    const onCellValueChanged = vi.fn();
    const OrigFileReader = globalThis.FileReader;
    class FailingFileReader {
      readAsDataURL() {
        this.result = null;
        this.onerror?.(new Event("error"));
        this.onloadend?.(new Event("loadend"));
      }
    }
    globalThis.FileReader = FailingFileReader;
    try {
      const onClose = vi.fn();
      render(
        <EditFile
          params={{
            value: "https://storage.test/keep.pdf",
            fileName: "keep.pdf",
            fileType: "pdf",
          }}
          onClose={onClose}
          onCellValueChanged={onCellValueChanged}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: /Replace/i }));
      const input = document.querySelector('input[type="file"]');
      const file = new File(["%PDF-1.4"], "broken.pdf", {
        type: "application/pdf",
      });
      await act(async () => {
        fireEvent.change(input, { target: { files: [file] } });
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Upload$/i }));
      });
      const saveBtn = await screen.findByRole("button", { name: /Save/i });
      fireEvent.click(saveBtn);

      expect(onCellValueChanged).not.toHaveBeenCalled();
      expect(onClose).not.toHaveBeenCalled();
      expect(snack).toHaveBeenCalledWith(
        "Error reading file",
        expect.objectContaining({ variant: "error" }),
      );
    } finally {
      globalThis.FileReader = OrigFileReader;
    }
  });

  it("FileCellRenderer does not call onCellValueChanged(null) when FileReader fails", async () => {
    const onCellValueChanged = vi.fn();
    const OrigFileReader = globalThis.FileReader;
    class FailingFileReader {
      readAsDataURL() {
        this.result = null;
        this.onerror?.(new Event("error"));
        this.onloadend?.(new Event("loadend"));
      }
    }
    globalThis.FileReader = FailingFileReader;
    try {
      renderInDatasetRoute(
        <FileCellRenderer
          {...baseProps}
          onCellValueChanged={onCellValueChanged}
          editable={true}
          value=""
        />,
      );
      fireEvent.click(screen.getByText("Upload file"));
      const inputs = document.querySelectorAll('input[type="file"]');
      const dialogInput = inputs[inputs.length - 1];
      const file = new File(["%PDF-1.4"], "broken.pdf", {
        type: "application/pdf",
      });
      await act(async () => {
        fireEvent.change(dialogInput, { target: { files: [file] } });
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: /^Upload$/i }));
      });
      expect(onCellValueChanged).not.toHaveBeenCalled();
      expect(snack).toHaveBeenCalledWith(
        "Error reading file",
        expect.objectContaining({ variant: "error" }),
      );
    } finally {
      globalThis.FileReader = OrigFileReader;
    }
  });
});

describe("EditFile fixes", () => {
  it("closes cleanly when clicking Save without choosing a replacement file", () => {
    const onClose = vi.fn();
    const onCellValueChanged = vi.fn();
    render(
      <EditFile
        params={{
          value: "https://cdn.example.com/docs/spec.pdf?token=abc",
          fileName: "spec.pdf",
          fileType: "pdf",
        }}
        onClose={onClose}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /Save/i }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(onCellValueChanged).not.toHaveBeenCalled();
    expect(snack).not.toHaveBeenCalled();
  });

  it("provides a Preview action inside EditFile", () => {
    render(
      <EditFile
        params={{
          value: "https://cdn.example.com/docs/spec.pdf",
          fileName: "spec.pdf",
          fileType: "pdf",
        }}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /Preview/i }));
    expect(usePdfPreviewStore.getState().openPdfPreviewDrawer).toMatchObject({
      name: "spec.pdf",
      type: "pdf",
      url: "https://cdn.example.com/docs/spec.pdf",
    });
  });

  it("shows Upload instead of Replace and hides Delete when the cell is empty", () => {
    render(
      <EditFile
        params={{ value: "", fileName: "", fileType: "" }}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
      />,
    );

    expect(screen.getByText("No file uploaded")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Upload/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Replace/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /Delete/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /Preview/i })).toBeNull();
  });
});

describe("ReplaceMediaDialog fixes", () => {
  it("validates Link URLs, accepts empty file.type .docx, and enforces 10 MB limit", async () => {
    const onUpload = vi.fn();
    const onClose = vi.fn();
    render(
      <ReplaceMediaDialog
        open={true}
        onClose={onClose}
        onUpload={onUpload}
        type="upload"
      />,
    );

    // Single-file input, 10 MB copy
    const input = document.querySelector('input[type="file"]');
    expect(input).not.toHaveAttribute("multiple");
    expect(screen.getByText(/up to 10 MB/i)).toBeInTheDocument();

    // Accepts .docx even when browser leaves file.type === ""
    const emptyMimeDocx = new File(["PK\x03\x04"], "notes.docx", { type: "" });
    await act(async () => {
      fireEvent.change(input, { target: { files: [emptyMimeDocx] } });
    });
    expect(await screen.findByText("notes.docx")).toBeInTheDocument();

    // Switch to Link tab -> rejects non-URL
    fireEvent.click(screen.getByRole("tab", { name: "Link" }));
    const linkInput = screen.getByPlaceholderText(
      "https://example.com/document.pdf",
    );
    expect(linkInput.value).toBe("");
    fireEvent.change(linkInput, { target: { value: "not-a-url" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Upload" }));
    });
    expect(onUpload).not.toHaveBeenCalled();
    expect(snack).toHaveBeenCalledWith(
      expect.stringMatching(/valid http/i),
      expect.objectContaining({ variant: "error" }),
    );

    // Valid https link succeeds
    fireEvent.change(linkInput, {
      target: { value: "https://example.com/report.pdf" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Upload" }));
    });
    expect(onUpload).toHaveBeenCalledWith("https://example.com/report.pdf");
    expect(onClose).toHaveBeenCalledOnce();
  });
});

describe("AudioWaveformModal Weblink save", () => {
  it("saves a valid Weblink audio URL on first Save click", async () => {
    const onCellValueChanged = vi.fn();
    const onClose = vi.fn();
    render(
      <AudioWaveformModal
        params={{ value: "" }}
        onClose={onClose}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Using Weblink" }));
    const input = screen.getByPlaceholderText("Enter audio url");
    fireEvent.change(input, {
      target: { value: "https://example.com/clip.mp3" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save/i }));
    });
    expect(onCellValueChanged).toHaveBeenCalledWith(
      expect.objectContaining({
        newValue: "https://example.com/clip.mp3",
      }),
    );
    expect(onClose).toHaveBeenCalledOnce();
  });
});

describe("ImagesCellRenderer multi-file error resilience", () => {
  it("commits valid files even when the last file fails FileReader", async () => {
    const onCellValueChanged = vi.fn();
    const OrigFileReader = window.FileReader;
    let callIdx = 0;
    class MockFileReader {
      readAsDataURL(file) {
        const idx = callIdx++;
        if (idx === 0) {
          this.result = `data:image/png;base64,${file.name}`;
          this.onload?.();
        } else {
          this.onerror?.(new Error("read failed"));
        }
      }
    }
    window.FileReader = MockFileReader;
    try {
      const { container } = renderInDatasetRoute(
        <ImagesCellRenderer
          editable={true}
          value=""
          formattedValueReason={() => ""}
          valueReason=""
          onCellValueChanged={onCellValueChanged}
          params={{ data: { row_id: "r1" }, column: { colId: "c1" } }}
        />,
      );
      const input = container.querySelector('input[type="file"]');
      const okFile = new File(["ok"], "ok.png", { type: "image/png" });
      const badFile = new File(["bad"], "bad.png", { type: "image/png" });
      await act(async () => {
        fireEvent.change(input, { target: { files: [okFile, badFile] } });
      });
      await waitFor(() => expect(onCellValueChanged).toHaveBeenCalledOnce());
      expect(
        JSON.parse(onCellValueChanged.mock.calls[0][0].newValue),
      ).toEqual(["data:image/png;base64,ok.png"]);
    } finally {
      window.FileReader = OrigFileReader;
    }
  });
});

describe("DataTab/common.js classic document filename, sparse valueSetter & error message", () => {
  it("embeds fileName into data: URI on classic document update and surfaces backend refusal text", async () => {
    const refreshServerSide = vi.fn();
    const rowNode = {
      id: "r1",
      data: { row_id: "r1", col1: { cell_value: "old" } },
    };
    const api = {
      getRowNode: () => rowNode,
      refreshCells: vi.fn(),
      refreshServerSide,
    };
    const writer = onCellValueChangedWrapper(
      { invalidateQueries: vi.fn() },
      "ds-1",
    );

    writer({
      api,
      data: rowNode.data,
      column: { colId: "col1", colDef: { dataType: "document" } },
      oldValue: "old",
      newValue: "data:application/pdf;base64,JVBERi0=",
      fileName: "handbook.pdf",
    });

    await waitFor(() => expect(net.post).toHaveBeenCalledOnce());
    expect(net.post.mock.calls[0][1].new_value).toBe(
      "data:application/pdf;name=handbook.pdf;base64,JVBERi0=",
    );

    // Non-schema_mismatch 400 error message is surfaced to the user
    net.post.mockRejectedValueOnce({
      statusCode: 400,
      response: { status: 400, data: { result: "Invalid PDF link" } },
    });
    writer({
      api,
      data: rowNode.data,
      column: { colId: "col1", colDef: { dataType: "document" } },
      oldValue: "old",
      newValue: "https://bad.example/file",
    });
    await waitFor(() =>
      expect(snack).toHaveBeenCalledWith(
        "Invalid PDF link. Reverting to previous value.",
        expect.objectContaining({ variant: "error" }),
      ),
    );
  });

  it("initializes sparse cell entries in valueSetter for text and datetime columns", () => {
    useChangeSetStore.getState().discard("ds-sparse");
    const textCol = getColumnConfig({
      eachCol: { id: "c_text", name: "Notes", data_type: "text", origin_type: "OTHERS" },
      queryClient: {},
      dataset: "ds-sparse",
      versioned: false,
    });
    const rowData = { row_id: "r1" };
    expect(textCol.valueSetter({ data: rowData, newValue: "filled" })).toBe(true);
    expect(rowData.c_text).toEqual({ cell_value: "filled" });

    const dtCol = getColumnConfig({
      eachCol: { id: "c_dt", name: "When", data_type: "datetime", origin_type: "OTHERS" },
      queryClient: {},
      dataset: "ds-sparse",
      versioned: false,
    });
    const dtRow = { row_id: "r2" };
    expect(dtCol.valueSetter({ data: dtRow, newValue: "2026-05-01 10:00:00" })).toBe(true);
    expect(dtRow.c_dt.cell_value).toBeInstanceOf(Date);
  });
});

describe("FieldEditor media guard", () => {
  it("refuses raw text editing for document/image/audio/persona types", () => {
    const onApply = vi.fn();
    render(
      <FieldEditor
        dataType="document"
        value="https://storage.test/documents/ds/abc.pdf"
        onApply={onApply}
        onCancel={vi.fn()}
      />,
    );
    expect(screen.getByTestId("field-editor-media-notice")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    const applyBtn = screen.getByRole("button", { name: /Apply/i });
    expect(applyBtn).toBeDisabled();
  });
});

describe("RowMedia / DocumentBlock inline PDF Expand and Preview", () => {
  it("renders inline PDF viewer and expands for extensionless S3 document URLs", () => {
    const url = "http://localhost:9005/fi-content-dev/documents/ds-1/uuid-123";
    const { container } = render(
      <RowMedia value={url} dataType="document" fileName="quarterly.pdf" />,
    );

    const obj = container.querySelector('object[type="application/pdf"]');
    expect(obj).not.toBeNull();
    expect(obj.getAttribute("data")).toBe(url);

    // Expand toggles cleanly
    const expandBtn = screen.getByRole("button", { name: /Expand/i });
    fireEvent.click(expandBtn);
    expect(
      screen.getByRole("button", { name: /Collapse/i }),
    ).toBeInTheDocument();

    // Preview button opens PdfPreviewDrawer with resolved filename & type
    fireEvent.click(screen.getByRole("button", { name: /Preview/i }));
    expect(usePdfPreviewStore.getState().openPdfPreviewDrawer).toMatchObject({
      name: "quarterly.pdf",
      type: "pdf",
      url,
    });
  });

  it("does not show a no-op Expand button for non-PDF .docx documents", () => {
    const url = "http://localhost:9005/fi-content-dev/documents/ds-1/uuid-456";
    const { container } = render(
      <RowMedia value={url} dataType="document" fileName="notes.docx" />,
    );

    expect(container.querySelector('object[type="application/pdf"]')).toBeNull();
    expect(screen.queryByRole("button", { name: /Expand/i })).toBeNull();
    expect(screen.getByRole("button", { name: /Preview/i })).toBeInTheDocument();
  });

  it("memoizes and revokes staged data: document blob URLs on unmount", () => {
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:https://app.test/doc-block-1");
    URL.revokeObjectURL = vi.fn();
    try {
      const stagedPdf = "data:application/pdf;base64,JVBERi0xLjQ=";
      const { rerender, unmount } = render(
        <RowMedia value={stagedPdf} dataType="document" fileName="draft.pdf" />,
      );
      expect(URL.createObjectURL).toHaveBeenCalledTimes(1);

      // Re-rendering with the same URL must NOT allocate a fresh blob URL
      rerender(
        <RowMedia value={stagedPdf} dataType="document" fileName="draft.pdf" />,
      );
      expect(URL.createObjectURL).toHaveBeenCalledTimes(1);

      unmount();
      expect(URL.revokeObjectURL).toHaveBeenCalledWith(
        "blob:https://app.test/doc-block-1",
      );
    } finally {
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    }
  });
});

describe("useFileSize stale size reset", () => {
  it("resets stale file size when the URL changes", async () => {
    const actual = await vi.importActual(
      "src/sections/common/Values/MediaViewers",
    );
    const { useFileSize: realUseFileSize } = actual;

    const origFetch = globalThis.fetch;
    globalThis.fetch = vi.fn((u) =>
      Promise.resolve({
        ok: true,
        headers: {
          get: () =>
            u.includes("first.pdf") ? "2048" : null,
        },
      }),
    );

    function SizeProbe({ url }) {
      const sz = realUseFileSize(url);
      return <span data-testid="file-size">{sz == null ? "none" : sz}</span>;
    }
    SizeProbe.propTypes = { url: PropTypes.string };

    try {
      const { rerender } = render(
        <SizeProbe url="https://storage.test/first.pdf" />,
      );
      await waitFor(() =>
        expect(screen.getByTestId("file-size")).toHaveTextContent("2048"),
      );

      rerender(<SizeProbe url="https://storage.test/second-no-len.pdf" />);
      await waitFor(() =>
        expect(screen.getByTestId("file-size")).toHaveTextContent("none"),
      );

      rerender(<SizeProbe url="data:application/pdf;base64,JVBERi0x" />);
      await waitFor(() =>
        expect(screen.getByTestId("file-size")).toHaveTextContent("6"),
      );
    } finally {
      globalThis.fetch = origFetch;
    }
  });
});
