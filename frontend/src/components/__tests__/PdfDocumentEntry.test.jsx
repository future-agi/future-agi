import React from "react";
import PropTypes from "prop-types";
import { fireEvent, render } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { route, openPreview } = vi.hoisted(() => ({
  route: {},
  openPreview: vi.fn(),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => route,
}));
vi.mock("src/utils/CommonStores/pdfPreviewStore", () => ({
  usePdfPreviewStoreShallow: (select) =>
    select({ setOpenPreviewPdfDrawer: openPreview }),
}));
vi.mock("src/components/tooltip", () => {
  const Tooltip = ({ children }) => <>{children}</>;
  Tooltip.propTypes = { children: PropTypes.node };
  return { default: Tooltip };
});
vi.mock("src/sections/common/DevelopCellRenderer/RenderMeta", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DoubleClickEditCell/ConfirmDelete",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DoubleClickEditCell/ReplaceMediaDialog",
  () => ({ default: () => null }),
);

import FileCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/FileCellRenderer";

beforeEach(() => {
  delete route.dataset;
  delete route.experimentId;
  openPreview.mockClear();
});

for (const entry of ["dataset", "experimentId"]) {
  describe(`PDF document entry: ${entry}`, () => {
    it.each([
      ["snake_case", { document_url: "/stored.pdf" }, "/stored.pdf"],
      ["legacy camelCase", { documentUrl: "/legacy.pdf" }, "/legacy.pdf"],
      ["cell URL", {}, "/cell.pdf"],
    ])(
      "opens the actual document from %s metadata",
      (_name, valueInfos, expected) => {
        route[entry] = "synthetic-id";
        const { container } = render(
          <FileCellRenderer
            value="/cell.pdf"
            valueInfos={valueInfos}
            editable
            formattedValueReason={() => ""}
          />,
        );
        fireEvent.click(container.querySelector(".icon-actions button"));
        expect(openPreview).toHaveBeenCalledOnce();
        expect(openPreview).toHaveBeenCalledWith(
          expect.objectContaining({ url: expected, type: "pdf" }),
        );
      },
    );

    it.each(["doc", "docx"])("opens %s documents as private", (type) => {
      route[entry] = "synthetic-id";
      const url = `/stored.${type}`;
      const { container } = render(
        <FileCellRenderer
          value={url}
          valueInfos={{ document_url: url }}
          editable
          formattedValueReason={() => ""}
        />,
      );
      fireEvent.click(container.querySelector(".icon-actions button"));
      expect(openPreview).toHaveBeenCalledOnce();
      expect(openPreview).toHaveBeenCalledWith(
        expect.objectContaining({ url, type, isPublic: false }),
      );
    });

    describe("document addresses", () => {
      const openCell = (value, valueInfos) => {
        route[entry] = "synthetic-id";
        const { container } = render(
          <FileCellRenderer
            value={value}
            valueInfos={valueInfos}
            editable
            formattedValueReason={() => ""}
          />,
        );
        fireEvent.click(container.querySelector(".icon-actions button"));
        expect(openPreview).toHaveBeenCalledOnce();
        return openPreview.mock.calls[0][0];
      };

      beforeEach(() => {
        vi.stubGlobal(
          "fetch",
          vi.fn(() => Promise.reject(new Error("No network in this test"))),
        );
      });
      afterEach(() => {
        vi.unstubAllGlobals();
      });

      it.each([
        // eslint-disable-next-line no-script-url -- refusal case
        "javascript:alert(1)//x.pdf",
        // eslint-disable-next-line no-script-url -- refusal case
        "JaVaScRiPt:alert(1)//x.pdf",
        "  javascript:alert(1)//x.pdf",
        "data:text/html,<script>alert(1)</script>",
        "//files.example.test/x.pdf",
        "x.pdf",
      ])("opens the preview without an address for %s", (value) => {
        expect(openCell(value, {}).url).toBe("");
        expect(globalThis.fetch).not.toHaveBeenCalled();
      });

      it("opens an https document at its own address", () => {
        // useFileSize asks for each address once, so each entry has its own.
        const url = `https://files.example.test/${entry}/x.pdf?version=7`;
        expect(openCell(url, {}).url).toBe(url);
        expect(globalThis.fetch).toHaveBeenCalledWith(url, { method: "HEAD" });
      });

      it.each(["document_url", "documentUrl"])(
        "uses the cell URL when %s is not a document address",
        (key) => {
          // eslint-disable-next-line no-script-url -- refusal case
          const valueInfos = { [key]: "javascript:alert(1)//x.pdf" };
          expect(openCell("/cell.pdf", valueInfos).url).toBe("/cell.pdf");
        },
      );
    });
  });
}
