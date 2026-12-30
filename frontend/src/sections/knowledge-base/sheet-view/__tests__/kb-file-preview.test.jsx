import React from "react";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { downloadMutateAsync } = vi.hoisted(() => ({
  downloadMutateAsync: vi.fn(),
}));

vi.mock("src/api/knowledge-base/files", () => ({
  useDownloadKnowledgeBaseFile: () => ({
    mutateAsync: downloadMutateAsync,
    isPending: false,
  }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => null,
}));

vi.mock("src/components/PdfDocumentPreview", () => ({
  default: ({ fileUrl }) => <div data-testid="pdf-preview">{fileUrl}</div>,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

import PdfPreviewDrawer from "src/components/PdfPreviewDrawer";
import { usePdfPreviewStore } from "src/utils/CommonStores/pdfPreviewStore";
import { TitleCell } from "../knowledge-cells";

describe("Knowledge Base file preview", () => {
  const createdUrls = [];
  const revokedUrls = [];
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;

  beforeEach(() => {
    downloadMutateAsync.mockReset();
    createdUrls.length = 0;
    revokedUrls.length = 0;
    usePdfPreviewStore.setState({ openPdfPreviewDrawer: null });

    URL.createObjectURL = vi.fn((blob) => {
      const url = `blob:https://app.test/${createdUrls.length + 1}`;
      createdUrls.push({ url, blob });
      return url;
    });
    URL.revokeObjectURL = vi.fn((url) => {
      revokedUrls.push(url);
    });
  });

  afterEach(() => {
    usePdfPreviewStore.setState({ openPdfPreviewDrawer: null });
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  });

  it("opens an authenticated blob preview when clicking a KB file title", async () => {
    const pdfBlob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    downloadMutateAsync.mockResolvedValueOnce(pdfBlob);

    render(
      <TitleCell
        value="handbook.pdf"
        data={{ id: "file-1", status: "Processed" }}
        knowledgeId="kb-1"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Preview handbook.pdf" }));

    await waitFor(() => {
      expect(downloadMutateAsync).toHaveBeenCalledWith({
        kbId: "kb-1",
        fileId: "file-1",
      });
    });

    const state = usePdfPreviewStore.getState().openPdfPreviewDrawer;
    expect(state).toEqual({
      isPublic: false,
      name: "handbook.pdf",
      type: "pdf",
      url: "blob:https://app.test/1",
    });
  });

  it.each([
    ["w8p3-beta.md", "md", "default.svg"],
    ["notes.txt", "txt", "txt.svg"],
    ["NOTES.TXT", "TXT", "txt.svg"],
    ["policy.docx", "docx", "docx.svg"],
    ["policy.rtf", "rtf", "rtf.svg"],
    ["handbook.pdf", "pdf", "pdf.svg"],
  ])(
    "shows the list row's icon for %s in the preview header",
    async (name, type, icon) => {
      const row = render(<TitleCell value={name} data={{ id: "file-1" }} />);
      const rowIcon = screen.getByAltText("document icon").getAttribute("src");
      expect(rowIcon).toBe(`/icons/fileIcons/${icon}`);
      row.unmount();

      vi.stubGlobal(
        "fetch",
        vi.fn(async () => ({ ok: true, text: async () => "text" })),
      );
      try {
        usePdfPreviewStore.getState().setOpenPreviewPdfDrawer({
          name,
          type,
          url: "blob:https://app.test/icon",
        });
        render(<PdfPreviewDrawer />);
        await waitFor(() =>
          expect(screen.getByAltText("document icon")).toHaveAttribute(
            "src",
            rowIcon,
          ),
        );
      } finally {
        vi.unstubAllGlobals();
      }
    },
  );

  it("keeps private Word documents off third-party viewers and shows a local download card", () => {
    usePdfPreviewStore.getState().setOpenPreviewPdfDrawer({
      isPublic: false,
      name: "policy.docx",
      type: "docx",
      url: "blob:https://app.test/doc-1",
    });

    render(<PdfPreviewDrawer />);

    expect(
      screen.getByText("Preview unavailable for this file type"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Download file").closest("button"),
    ).toBeInTheDocument();
    expect(document.querySelector("iframe")).toBeNull();
    expect(document.body.innerHTML).not.toContain("officeapps.live.com");
  });

  it("treats a document as private when its visibility is omitted", () => {
    usePdfPreviewStore.getState().setOpenPreviewPdfDrawer({
      name: "policy.docx",
      type: "docx",
      url: "https://files.example.test/policy.docx",
    });

    const state = usePdfPreviewStore.getState().openPdfPreviewDrawer;
    expect(state.isPublic).toBe(false);

    render(<PdfPreviewDrawer />);

    expect(
      screen.getByText("Preview unavailable for this file type"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Download file").closest("button"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Load external content" }),
    ).toBeNull();
    expect(document.body.innerHTML).not.toContain("officeapps.live.com");
  });

  it("offers the external viewer for a document marked public", () => {
    usePdfPreviewStore.getState().setOpenPreviewPdfDrawer({
      isPublic: true,
      name: "brochure.docx",
      type: "docx",
      url: "https://files.example.test/brochure.docx",
    });

    render(<PdfPreviewDrawer />);

    expect(
      screen.getByRole("button", { name: "Load external content" }),
    ).toBeInTheDocument();
  });

  it("renders an image preview in the drawer and revokes blob URLs on close", () => {
    usePdfPreviewStore.getState().setOpenPreviewPdfDrawer({
      isPublic: false,
      name: "diagram.png",
      type: "png",
      url: "blob:https://app.test/img-1",
    });

    render(<PdfPreviewDrawer />);

    const img = screen.getByAltText("diagram.png");
    expect(img).toHaveAttribute("src", "blob:https://app.test/img-1");

    usePdfPreviewStore.getState().closePreview();
    expect(revokedUrls).toContain("blob:https://app.test/img-1");
  });
});
