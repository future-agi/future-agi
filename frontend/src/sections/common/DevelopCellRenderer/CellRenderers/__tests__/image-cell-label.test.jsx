import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ImageCellRenderer from "../ImageCellRenderer";

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "dataset-1" }),
}));

const base = {
  editable: true,
  onCellValueChanged: vi.fn(),
  params: {},
  formattedValueReason: () => "",
  valueReason: [],
};

describe("image cell", () => {
  describe("empty cell box", () => {
    it("fits inside a grid row instead of forcing a taller box", () => {
      render(<ImageCellRenderer {...base} value="" />);
      const box = screen.getByLabelText("Upload image").parentElement;
      expect(getComputedStyle(box).borderStyle).toBe("dashed");
      expect(getComputedStyle(box).minHeight).not.toBe("60px");
    });
  });

  describe("empty cell label", () => {
    it("is icon-only with the full label on the control, so a narrow column never clips it", () => {
      const { container } = render(<ImageCellRenderer {...base} value="" />);
      const control = screen.getByLabelText("Upload image");
      expect(control.tagName).toBe("LABEL");
      expect(screen.queryByText("Upload image")).toBeNull();
      expect(screen.queryByText(/click here/i)).not.toBeInTheDocument();
      expect(container.querySelector("br")).toBeNull();
      expect(control).toHaveAttribute("title", "Upload image");
    });
  });
});
