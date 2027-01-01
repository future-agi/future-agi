import React from "react";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import localWorkerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";
import openjpegWasmUrl from "pdfjs-dist/wasm/openjpeg.wasm?url";
import openjpegFallbackUrl from "pdfjs-dist/wasm/openjpeg_nowasm_fallback.js?url";
import { safePdfDocumentOptions } from "../pdf-document-options.mjs";
import { replayIntegration } from "@sentry-internal/replay";
import { REPLAY_BLOCK_ATTRIBUTE } from "src/utils/replay-block";
import { FILTERED_URL_MARKER } from "src/utils/replay-link-events";
import { createSentryReplay } from "src/utils/sentry-replay";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

const { viewer, worker, preview, page } = vi.hoisted(() => ({
  viewer: { props: null, onItemClick: null },
  worker: {},
  preview: { url: "blob:https://example.invalid/owned-document" },
  page: { props: null },
}));

vi.mock("react-pdf", async () => {
  const { default: PropTypes } = await import("prop-types");
  const Document = (props) => {
    viewer.props = props;
    // react-pdf's link service keeps the onItemClick of the first render.
    viewer.onItemClick ??= props.onItemClick;
    return <div data-testid="pdf-rendered">PDF preview{props.children}</div>;
  };
  Document.propTypes = {
    children: PropTypes.node,
    onItemClick: PropTypes.func,
  };
  const Page = (props) => {
    page.props = props;
    return <div ref={props.inputRef}>Rendered page {props.pageNumber}</div>;
  };
  Page.propTypes = {
    pageNumber: PropTypes.number,
    inputRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  };
  return { pdfjs: { GlobalWorkerOptions: worker }, Document, Page };
});
vi.mock("src/utils/CommonStores/pdfPreviewStore", () => ({
  usePdfPreviewStoreShallow: (selector) =>
    selector({
      openPdfPreviewDrawer: preview.open
        ? {
            url: preview.url,
            name: preview.name ?? "ordinary.pdf",
            type: preview.type,
            isPublic: preview.isPublic,
          }
        : null,
      closePreview: () => {},
    }),
}));
vi.mock("src/components/loading-screen", () => ({ LoadingScreen: () => null }));
vi.mock("src/utils/logger", () => ({ default: { error: vi.fn() } }));
vi.mock("src/sections/knowledge-base/sheet-view/icons", () => ({
  getFileIcon: () => "/icon.svg",
}));
vi.mock("../iconify", () => ({ default: () => null }));
vi.mock("../svg-color", () => ({ default: () => null }));
vi.mock("../common", () => ({
  errorMessages: {
    notAccessible: "The file is not accessible or has been moved.",
    formatNotSupported: "This file format is not supported.",
    networkError: "Network error occurred while loading the file.",
  },
}));
vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

import PdfPreviewDrawer from "../PdfPreviewDrawer";

beforeEach(() => {
  preview.url = "blob:https://example.invalid/owned-document";
  preview.name = undefined;
  preview.open = true;
  preview.type = "pdf";
  preview.isPublic = undefined;
  viewer.props = null;
  viewer.onItemClick = null;
  page.props = null;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
});

describe("PDF preview rendering", () => {
  it("renders the document with its matching local worker", () => {
    render(<PdfPreviewDrawer />);
    expect(screen.getByTestId("pdf-rendered")).toHaveTextContent("PDF preview");
    expect(viewer.props.file).toBe(preview.url);
    expect(worker.workerSrc).toBe(localWorkerUrl);
    expect(worker.workerSrc).not.toMatch(/^https?:\/\//);
  });

  it("loads the JPEG 2000 image decoder from the application origin", () => {
    render(<PdfPreviewDrawer />);
    const { wasmUrl } = viewer.props.options;
    expect(wasmUrl).toEqual(expect.any(String));
    // PDF.js requires a directory URL and loads each decoder file by name from it.
    expect(wasmUrl).toMatch(/\/$/);
    expect(new URL(wasmUrl).origin).toBe(window.location.origin);
    for (const [name, url] of [
      ["openjpeg.wasm", openjpegWasmUrl],
      ["openjpeg_nowasm_fallback.js", openjpegFallbackUrl],
    ]) {
      expect(new URL(name, wasmUrl).href).toBe(
        new URL(url, window.location.href).href,
      );
    }
  });

  it("forces PDF.js evaluation off without discarding normal document options", () => {
    render(<PdfPreviewDrawer />);
    expect(viewer.props.options.isEvalSupported).toBe(false);
    const original = {
      url: preview.url,
      cMapUrl: "/cmaps/",
      isEvalSupported: true,
    };
    const options = safePdfDocumentOptions(original);
    expect(options).toEqual({ ...original, isEvalSupported: false });
    expect(original.isEvalSupported).toBe(true);
  });

  it("renders pages and retains bounded, accessible navigation", () => {
    render(<PdfPreviewDrawer />);
    act(() => viewer.props.onLoadSuccess({ numPages: 2 }));
    expect(screen.getByText("Page 1 of 2")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Previous page" }),
    ).toBeDisabled();
    expect(page.props.pageNumber).toBe(1);
    expect(page.props.renderTextLayer).toBe(true);
    expect(page.props.renderAnnotationLayer).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(screen.getByText("Page 2 of 2")).toBeVisible();
    expect(page.props.pageNumber).toBe(2);
    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
    expect(page.props.pageNumber).toBe(1);
  });

  it("follows internal PDF links to their page", () => {
    render(<PdfPreviewDrawer />);
    act(() => viewer.props.onLoadSuccess({ numPages: 3 }));
    expect(page.props.renderAnnotationLayer).toBe(true);
    act(() => viewer.onItemClick({ dest: [], pageIndex: 2, pageNumber: 3 }));
    expect(screen.getByText("Page 3 of 3")).toBeVisible();
    expect(page.props.pageNumber).toBe(3);
    // A destination outside the document keeps the current page.
    act(() => viewer.onItemClick({ dest: [], pageIndex: 8, pageNumber: 9 }));
    expect(page.props.pageNumber).toBe(3);
    act(() => viewer.onItemClick({ dest: [], pageIndex: 0, pageNumber: 1 }));
    expect(screen.getByText("Page 1 of 3")).toBeVisible();
  });

  describe("internal links to a position on a page", () => {
    // A 612x792 pt page drawn 1.5x wide, 48px below the top of the scrolled
    // preview (under the page buttons). PDF y coordinates run up from the
    // bottom of the page, so a point y pt up sits (792 - y) * 1.5 px down.
    const PAGE_OFFSET = 48;
    const SCALE = 1.5;
    const pageRef = { num: 6, gen: 0 };
    // PDF.js viewports: unrotated, and turned 90 degrees clockwise (where
    // the view runs down the page's x axis).
    const renderedPage = (pageNumber, rotation = 0) => {
      const [w, h] = rotation === 90 ? [792, 612] : [612, 792];
      return {
        pageNumber,
        width: w * SCALE,
        originalWidth: w,
        getViewport: ({ scale }) => ({
          viewBox: [0, 0, 612, 792],
          height: h * scale,
          convertToViewportPoint: (x, y) =>
            rotation === 90
              ? [y * scale, x * scale]
              : [x * scale, (792 - y) * scale],
        }),
      };
    };
    const below = (y) => PAGE_OFFSET + (792 - y) * SCALE;

    const openDocument = (numPages) => {
      render(<PdfPreviewDrawer />);
      act(() => viewer.props.onLoadSuccess({ numPages }));
      const scroller = screen.getByTestId("pdf-rendered").parentElement;
      // jsdom has no layout: give the preview a scroll position and place
      // the page element below the page buttons.
      let scrollTop = 0;
      Object.defineProperty(scroller, "scrollTop", {
        configurable: true,
        get: () => scrollTop,
        set: (value) => {
          scrollTop = value;
        },
      });
      scroller.getBoundingClientRect = () => ({ top: 100 });
      const paint = (pageNumber, rotation) => {
        const element = screen.getByText(`Rendered page ${pageNumber}`);
        element.getBoundingClientRect = () => ({
          top: 100 + PAGE_OFFSET - scrollTop,
        });
        act(() =>
          page.props.onRenderSuccess?.(renderedPage(pageNumber, rotation)),
        );
      };
      paint(1);
      return { scroller, paint };
    };

    it("scrolls to an /XYZ destination on the current page", () => {
      const { scroller } = openDocument(2);
      act(() =>
        viewer.onItemClick({
          dest: [pageRef, { name: "XYZ" }, 72, 300, null],
          pageIndex: 0,
          pageNumber: 1,
        }),
      );
      expect(page.props.pageNumber).toBe(1);
      expect(scroller.scrollTop).toBe(below(300));
    });

    it("opens an /XYZ destination on another page at its position", () => {
      const { scroller, paint } = openDocument(2);
      scroller.scrollTop = 40;
      act(() =>
        viewer.onItemClick({
          dest: [pageRef, { name: "XYZ" }, 0, 500, 0],
          pageIndex: 1,
          pageNumber: 2,
        }),
      );
      expect(screen.getByText("Page 2 of 2")).toBeVisible();
      paint(2);
      expect(scroller.scrollTop).toBe(below(500));
      // Repainting the same page (for example on resize) keeps the reader's place.
      scroller.scrollTop = 25;
      paint(2);
      expect(scroller.scrollTop).toBe(25);
    });

    it("uses the top of /FitH, /FitBH and /FitR destinations", () => {
      const { scroller } = openDocument(1);
      for (const [dest, top] of [
        [[pageRef, { name: "FitH" }, 600], 600],
        [[pageRef, { name: "FitBH" }, 450], 450],
        [[pageRef, { name: "FitR" }, 72, 100, 300, 250], 250],
      ]) {
        act(() => viewer.onItemClick({ dest, pageIndex: 0, pageNumber: 1 }));
        expect(scroller.scrollTop).toBe(below(top));
      }
    });

    it("shows the page buttons and the top of the page for whole-page destinations", () => {
      const { scroller, paint } = openDocument(3);
      for (const [dest, pageNumber] of [
        [[pageRef, { name: "Fit" }], 2],
        [[pageRef, { name: "FitV" }, 72], 3],
        [[pageRef, { name: "XYZ" }, null, null, null], 1],
        [[pageRef, { name: "FitH" }, null], 2],
      ]) {
        scroller.scrollTop = 500;
        act(() =>
          viewer.onItemClick({ dest, pageIndex: pageNumber - 1, pageNumber }),
        );
        paint(pageNumber);
        expect(page.props.pageNumber).toBe(pageNumber);
        expect(scroller.scrollTop).toBe(0);
        expect(screen.getByText(`Page ${pageNumber} of 3`)).toBeVisible();
      }
    });

    it("keeps the scroll position for a destination without a vertical position on the current page", () => {
      const { scroller } = openDocument(1);
      for (const dest of [
        [pageRef, { name: "XYZ" }, 72, null, null],
        [pageRef, { name: "FitH" }, null],
        [pageRef, { name: "FitV" }, 72],
      ]) {
        scroller.scrollTop = 500;
        act(() => viewer.onItemClick({ dest, pageIndex: 0, pageNumber: 1 }));
        expect(scroller.scrollTop).toBe(500);
      }
    });

    it("scrolls to the destination's position on a rotated page", () => {
      const { scroller, paint } = openDocument(2);
      act(() =>
        viewer.onItemClick({
          dest: [pageRef, { name: "XYZ" }, 300, 500, null],
          pageIndex: 1,
          pageNumber: 2,
        }),
      );
      paint(2, 90);
      // Turned 90 degrees, x runs down the view.
      expect(scroller.scrollTop).toBe(PAGE_OFFSET + 300 * SCALE);
      for (const [dest, top] of [
        [[pageRef, { name: "FitV" }, 200], 200],
        [[pageRef, { name: "FitR" }, 100, 50, 400, 250], 100],
      ]) {
        act(() => viewer.onItemClick({ dest, pageIndex: 1, pageNumber: 2 }));
        expect(scroller.scrollTop).toBe(PAGE_OFFSET + top * SCALE);
      }
      // A top alone does not place a point vertically on this page.
      scroller.scrollTop = 70;
      act(() =>
        viewer.onItemClick({
          dest: [pageRef, { name: "FitH" }, 600],
          pageIndex: 1,
          pageNumber: 2,
        }),
      );
      expect(scroller.scrollTop).toBe(70);
    });

    it("does not scroll when the page buttons change page", () => {
      const { scroller, paint } = openDocument(2);
      act(() =>
        viewer.onItemClick({
          dest: [pageRef, { name: "XYZ" }, 0, 500, null],
          pageIndex: 1,
          pageNumber: 2,
        }),
      );
      // The reader moves on before the linked page has painted.
      fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
      scroller.scrollTop = 30;
      paint(1);
      expect(page.props.pageNumber).toBe(1);
      expect(scroller.scrollTop).toBe(30);
    });
  });

  it("keeps link annotations and opens external links in a new tab", () => {
    render(<PdfPreviewDrawer />);
    act(() => viewer.props.onLoadSuccess({ numPages: 1 }));
    expect(viewer.props.externalLinkTarget).toBe("_blank");
    expect(viewer.props.externalLinkRel.split(" ")).toEqual(
      expect.arrayContaining(["noopener", "noreferrer"]),
    );
    const link = { subtype: "Link", url: "https://example.com/" };
    expect(
      page.props.filterAnnotations({
        annotations: [
          link,
          { subtype: "Widget" },
          { subtype: "FileAttachment" },
        ],
      }),
    ).toEqual([link]);
  });

  describe("session replay", () => {
    // Synthetic document URL. The synthetic addresses here use parameters no
    // earlier URL filter removes, so each result shows this change's
    // filtering whether or not such a filter runs first; one signed case
    // below checks only that its signature is not recorded.
    const documentAddress = "https://files.example.test/doc/report?version=7";
    const blocked = "[data-sentry-block], .ph-no-capture";
    // The network span Replay records when pdf.js fetches a document, through
    // the beforeAddRecordingEvent Replay is created with.
    const recordFetch = (address) => {
      createSentryReplay();
      const { beforeAddRecordingEvent } =
        vi.mocked(replayIntegration).mock.calls.at(-1)[0];
      return beforeAddRecordingEvent({
        type: 5,
        timestamp: 1,
        data: {
          tag: "performanceSpan",
          payload: {
            op: "resource.fetch",
            description: address,
            startTimestamp: 1,
            endTimestamp: 2,
          },
        },
      });
    };

    // react-pdf is mocked, as PDF.js cannot render a page in jsdom: the
    // mocked Page element stands in for react-pdf's page element, which holds
    // the canvas, the text layer and the link layer PDF.js writes.
    it("records each rendered page as a blocked box and keeps the page buttons", () => {
      render(<PdfPreviewDrawer />);
      act(() => viewer.props.onLoadSuccess({ numPages: 2 }));
      const pageBox = (n) =>
        screen.getByText(`Rendered page ${n}`).parentElement;

      const first = pageBox(1);
      expect(first).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE, "");
      expect(first).toHaveClass(REPLAY_BLOCK_CLASS);
      // The only block in the drawer, with nothing around it blocked.
      expect(document.querySelectorAll(blocked)).toHaveLength(1);
      expect(first.parentElement.closest(blocked)).toBeNull();
      // A link the link layer writes into the page is inside the block.
      const link = document.createElement("a");
      link.setAttribute("href", documentAddress);
      screen.getByText("Rendered page 1").append(link);
      expect(link.closest(blocked)).toBe(first);

      // The page buttons and the page count stay recorded.
      for (const name of ["Previous page", "Next page"]) {
        const button = screen.getByRole("button", { name });
        expect(button.closest(blocked)).toBeNull();
      }
      expect(screen.getByText("Page 1 of 2").closest(blocked)).toBeNull();

      fireEvent.click(screen.getByRole("button", { name: "Next page" }));
      const second = pageBox(2);
      expect(second).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE, "");
      expect(second).toHaveClass(REPLAY_BLOCK_CLASS);
    });

    it("blocks the Office viewer frame, whose address holds the document URL", () => {
      preview.url = documentAddress;
      preview.type = "docx";
      preview.isPublic = true;
      render(<PdfPreviewDrawer />);
      // External content stays gated behind explicit user consent before mounting.
      expect(document.querySelector("iframe")).toBeNull();
      fireEvent.click(
        screen.getByRole("button", { name: "Load external content" }),
      );
      // The drawer renders in a portal, outside the render container.
      const frame = document.querySelector("iframe");
      expect(frame).not.toBeNull();
      expect(frame.getAttribute("src")).toContain(
        encodeURIComponent(documentAddress),
      );
      expect(frame).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE, "");
      expect(frame).toHaveClass(REPLAY_BLOCK_CLASS);
      // Only the frame: its container and the drawer header stay recorded.
      expect(frame.parentElement.closest(blocked)).toBeNull();
      expect(screen.getByText(/^ordinary\.pdf/).closest(blocked)).toBeNull();
    });

    it("keeps the document URL out of the frame's Replay resource span", () => {
      preview.url = documentAddress;
      preview.type = "docx";
      preview.isPublic = true;
      render(<PdfPreviewDrawer />);
      fireEvent.click(
        screen.getByRole("button", { name: "Load external content" }),
      );
      const src = document.querySelector("iframe").getAttribute("src");

      createSentryReplay();
      const { beforeAddRecordingEvent } =
        vi.mocked(replayIntegration).mock.calls.at(-1)[0];
      // The resource span Replay records when the frame loads.
      const recorded = beforeAddRecordingEvent({
        type: 5,
        timestamp: 1,
        data: {
          tag: "performanceSpan",
          payload: {
            op: "resource.iframe",
            description: src,
            startTimestamp: 1,
            endTimestamp: 2,
            data: { size: 0 },
          },
        },
      });
      expect(recorded.data.payload.description).toBe(
        `https://view.officeapps.live.com/op/embed.aspx?src=${FILTERED_URL_MARKER}`,
      );
      expect(JSON.stringify(recorded)).not.toContain("files.example.test");
    });

    it("keeps the previewed address out of Replay while open and after close", () => {
      const address = "https://files.example.test/doc/drawer.pdf?version=d7";
      const description = () => recordFetch(address).data.payload.description;
      expect(description()).toBe(address);

      preview.url = address;
      const { rerender } = render(<PdfPreviewDrawer />);
      // pdf.js is given the address to fetch.
      expect(viewer.props.file).toBe(address);
      expect(description()).toBe(FILTERED_URL_MARKER);

      // A span sent after the preview has closed is filtered too.
      preview.open = false;
      rerender(<PdfPreviewDrawer />);
      expect(description()).toBe(FILTERED_URL_MARKER);
    });

    it("keeps a signed previewed address's signature out of Replay", () => {
      const signature = "sigval-drawer-9";
      const address = `https://files.example.test/doc/signed.pdf?X-Amz-Signature=${signature}&version=d9`;
      preview.url = address;
      render(<PdfPreviewDrawer />);
      expect(JSON.stringify(recordFetch(address))).not.toContain(signature);
    });
  });

  it("reports unreadable documents without rendering a stale page", () => {
    render(<PdfPreviewDrawer />);
    act(() => viewer.props.onLoadError(new Error("invalid PDF")));
    expect(screen.getByText("Unable to preview this document")).toBeVisible();
    expect(page.props).toBeNull();
  });

  it("reports a newly opened preview with no document metadata", () => {
    preview.open = false;
    preview.url = undefined;
    preview.type = undefined;
    const { rerender } = render(<PdfPreviewDrawer />);
    expect(screen.queryByText("Unable to preview this document")).toBeNull();
    preview.open = true;
    rerender(<PdfPreviewDrawer />);
    expect(screen.getByText("Unable to preview this document")).toBeVisible();
    expect(viewer.props).toBeNull();
  });

  it("shows an error without rendering when the document URL is missing", () => {
    preview.url = undefined;
    render(<PdfPreviewDrawer />);
    expect(screen.getByText("Unable to preview this document")).toBeVisible();
    expect(viewer.props).toBeNull();
  });

  it("handles unknown file types without infinite re-render and without appending .unknown to title", () => {
    preview.url = "https://files.example.test/doc/archive";
    preview.type = "unknown";
    render(<PdfPreviewDrawer />);
    expect(screen.getByText("Unable to preview this document")).toBeVisible();
    expect(screen.queryByText(/\.unknown/)).toBeNull();
    expect(viewer.props).toBeNull();
  });

  it("does not duplicate case-insensitive extension in the drawer title", () => {
    preview.url = "https://files.example.test/doc/REPORT.PDF";
    preview.name = "REPORT.PDF";
    preview.type = "pdf";
    render(<PdfPreviewDrawer />);
    expect(screen.getByText("REPORT.PDF")).toBeVisible();
    expect(screen.queryByText("REPORT.PDF.pdf")).toBeNull();
  });

  it("retries failed text fetches on reopen instead of caching the failed URL", async () => {
    const origFetch = globalThis.fetch;
    const mockFetch = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("transient network error"))
      .mockResolvedValueOnce({
        ok: true,
        text: async () => "Recovered text content",
      });
    globalThis.fetch = mockFetch;
    try {
      preview.open = true;
      preview.type = "txt";
      preview.url = "https://files.example.test/doc/retry-me.txt";
      const { rerender } = render(<PdfPreviewDrawer />);
      expect(
        await screen.findByText("Unable to preview this document"),
      ).toBeVisible();
      preview.open = false;
      rerender(<PdfPreviewDrawer />);
      preview.open = true;
      rerender(<PdfPreviewDrawer />);
      expect(
        await screen.findByText("Recovered text content"),
      ).toBeVisible();
      expect(mockFetch).toHaveBeenCalledTimes(2);
    } finally {
      globalThis.fetch = origFetch;
    }
  });
});

describe("PdfPreviewDrawer text preview replay blocking", () => {
  it("marks plain text previews with replay block attributes", async () => {
    const origFetch = globalThis.fetch;
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      text: async () => "Document text preview content",
    });
    try {
      preview.open = true;
      preview.type = "txt";
      preview.url = "https://files.example.test/doc/notes.txt?version=1";
      render(<PdfPreviewDrawer />);
      const textNode = await screen.findByText("Document text preview content");
      const blocked = textNode.closest(`[${REPLAY_BLOCK_ATTRIBUTE}]`);
      expect(blocked).not.toBeNull();
      expect(blocked.classList.contains(REPLAY_BLOCK_CLASS)).toBe(true);
    } finally {
      globalThis.fetch = origFetch;
    }
  });
});

describe("PdfPreviewDrawer document addresses", () => {
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;
  let openWindow;
  let clickLink;
  let saved;

  // Clicks "Download file" in the header and waits for the download to end.
  const download = () =>
    act(async () => {
      fireEvent.click(screen.getByTitle("Download file"));
    });

  beforeEach(() => {
    saved = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(new TypeError("Failed to fetch"))),
    );
    openWindow = vi.spyOn(window, "open").mockReturnValue(null);
    clickLink = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function recordSavedFile() {
        saved.push({ href: this.href, download: this.download });
      });
    URL.createObjectURL = vi.fn(() => "blob:https://app.test/copy");
    URL.revokeObjectURL = vi.fn();
  });

  afterEach(() => {
    openWindow.mockRestore();
    clickLink.mockRestore();
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
    vi.unstubAllGlobals();
  });

  describe.each([
    // eslint-disable-next-line no-script-url -- refusal case
    "javascript:alert(1)",
    // eslint-disable-next-line no-script-url -- refusal case
    "JaVaScRiPt:alert(1)//x.pdf",
    "  javascript:alert(1)",
    "java\nscript:alert(1)",
    "vbscript:msgbox(1)",
    "data:text/html,<script>alert(1)</script>",
    "//files.example.test/report.pdf",
    "report.pdf",
  ])("with the address %j", (address) => {
    it.each(["pdf", "txt", "png", "docx"])(
      "shows the error state for a %s and loads, saves and opens nothing",
      async (type) => {
        preview.url = address;
        preview.type = type;
        preview.isPublic = true;
        render(<PdfPreviewDrawer />);
        expect(
          screen.getByText("Unable to preview this document"),
        ).toBeVisible();
        expect(viewer.props).toBeNull();
        expect(screen.queryByAltText("ordinary.pdf")).toBeNull();
        expect(
          screen.queryByRole("button", { name: "Load external content" }),
        ).toBeNull();

        expect(screen.getByTitle("Download file")).toBeDisabled();
        await download();
        expect(globalThis.fetch).not.toHaveBeenCalled();
        expect(saved).toEqual([]);
        expect(openWindow).not.toHaveBeenCalled();
      },
    );
  });

  it.each([
    "https://files.example.test/report.pdf?version=7",
    "http://localhost:9000/bucket/documents/ds-1/3f0c9a",
    "/media/report.pdf",
  ])("opens %s in a new tab when it cannot be fetched", async (address) => {
    preview.url = address;
    render(<PdfPreviewDrawer />);
    expect(viewer.props.file).toBe(address);
    await download();
    expect(globalThis.fetch).toHaveBeenCalledWith(address);
    expect(saved).toEqual([]);
    expect(openWindow).toHaveBeenCalledOnce();
    expect(openWindow).toHaveBeenCalledWith(
      address,
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("saves a fetched document under its name", async () => {
    const blob = new Blob(["%PDF-1.4"], { type: "application/pdf" });
    globalThis.fetch.mockResolvedValue({ blob: async () => blob });
    preview.url = "https://files.example.test/report.pdf";
    render(<PdfPreviewDrawer />);
    await download();
    expect(URL.createObjectURL).toHaveBeenCalledWith(blob);
    expect(saved).toEqual([
      { href: "blob:https://app.test/copy", download: "ordinary.pdf" },
    ]);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith(
      "blob:https://app.test/copy",
    );
    expect(openWindow).not.toHaveBeenCalled();
  });

  it("saves a blob: document directly and keeps it open", async () => {
    render(<PdfPreviewDrawer />);
    await download();
    expect(saved).toEqual([{ href: preview.url, download: "ordinary.pdf" }]);
    expect(globalThis.fetch).not.toHaveBeenCalled();
    expect(URL.revokeObjectURL).not.toHaveBeenCalled();
    expect(openWindow).not.toHaveBeenCalled();
  });
});
