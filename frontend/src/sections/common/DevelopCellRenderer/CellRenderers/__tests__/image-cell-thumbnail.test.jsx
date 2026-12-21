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
  describe("grid thumbnail", () => {
    it("shows the whole image on a neutral background", () => {
      render(
        <ImageCellRenderer
          {...base}
          value="data:image/png;base64,AAAA"
          editable={false}
        />,
      );
      const img = document.querySelector("img");
      expect(img).toHaveStyle({ objectFit: "contain" });
      expect(getComputedStyle(img.parentElement).backgroundColor).not.toMatch(
        /^(|transparent|rgba\(0, 0, 0, 0\))$/,
      );
    });
  });
});
