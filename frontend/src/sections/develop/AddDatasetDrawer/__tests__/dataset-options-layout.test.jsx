// New dataset drawer: every option draws one icon set at the design
// system's icon.lg size, Hugging Face shows its own logo, and a card with a
// docs link ends on that link (no hover chevron holding space after it).
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { dsSize } from "src/theme/ds-tokens";
import DatasetOptions from "../DatasetOptions";
import { IMPORT_OPTIONS, ROW_IMPORT_OPTIONS } from "../../importOptions";

afterEach(cleanup);

describe("New dataset options", () => {
  it("use Solar line icons, except Hugging Face's own logo", () => {
    for (const o of [...IMPORT_OPTIONS, ...ROW_IMPORT_OPTIONS]) {
      if (o.id === "importFromHuggingface") {
        expect(o.icons).toBe("hugging_face");
        expect(o.iconify).toBeUndefined();
      } else {
        expect(o.icons).toBeUndefined();
        expect(o.iconify).toMatch(/^solar:.+-linear$/);
      }
    }
  });

  it("draw the Hugging Face logo at icon.lg", () => {
    const { container } = render(
      <DatasetOptions title="Hugging Face" icons="hugging_face" />,
    );
    const img = container.querySelector("img");
    expect(img).toHaveAttribute("src", "/icons/datasets/hugging_face.svg");
    expect(img).toHaveAttribute("width", String(dsSize.icon.lg));
    expect(dsSize.icon.lg).toBe(18);
  });

  it("a card with a docs link ends on the link", () => {
    const { container } = render(
      <DatasetOptions
        title="Upload a file"
        iconify="solar:upload-linear"
        docs="https://docs.example/upload"
        docsLabel="CSV format"
      />,
    );
    const card = screen.getByRole("button", { name: /Upload a file/ });
    const link = screen.getByRole("link", { name: /CSV format/ });
    expect(card.lastElementChild).toBe(link);
    expect(container.querySelector(".opt-chevron")).toBeNull();
  });

  it("a card without a link keeps its hover chevron", () => {
    const { container } = render(
      <DatasetOptions title="Copy" iconify="solar:copy-linear" />,
    );
    expect(container.querySelector(".opt-chevron")).not.toBeNull();
  });
});
