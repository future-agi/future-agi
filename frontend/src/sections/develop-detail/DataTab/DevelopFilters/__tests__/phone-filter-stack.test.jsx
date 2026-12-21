// Step 20 (dataset filter at 390 px): the AI box's example is a plain
// sentence that fits the panel, and a condition's value takes the row's
// width on a phone (Column, operator and value stack full width there);
// desktop keeps its fixed value widths.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, within } from "src/utils/test-utils";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

vi.mock("src/hooks/useDashboards", () => ({
  useDatasetColumnValues: () => ({
    data: [],
    isLoading: false,
    isError: false,
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  }),
}));

import {
  DATASET_FILTER_AI_PLACEHOLDER,
  DatasetColumnValuePicker,
  PHONE_FILTER_ROW_STYLES,
  valuePickerSx,
} from "../DevelopFilterBox";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const pickerBox = (container) =>
  container.querySelector("[data-dataset-filter-value]");

describe("dataset filter AI example", () => {
  it("is a plain sentence short enough for a 390 px panel", () => {
    expect(DATASET_FILTER_AI_PLACEHOLDER).toBe(
      "e.g. rows with an empty column",
    );
    expect(DATASET_FILTER_AI_PLACEHOLDER.length).toBeLessThanOrEqual(36);
    expect(DATASET_FILTER_AI_PLACEHOLDER).not.toMatch(/\w\.\w+\.\w/);
  });
});

describe("dataset filter value at 390 px", () => {
  it("takes the row's width on a phone, with no fixed cap", () => {
    expect(valuePickerSx(true, { minWidth: 160, maxWidth: 320 })).toEqual({
      flex: "1 1 calc(100% - 32px)",
      minWidth: 0,
      maxWidth: "100%",
    });
  });

  it("keeps the desktop widths at 1440 px", () => {
    expect(valuePickerSx(false, { minWidth: 160, maxWidth: 320 })).toEqual({
      flex: 1,
      minWidth: 160,
      maxWidth: 320,
    });
  });

  it.each([
    [390, "100%"],
    [1440, "240px"],
  ])("a text value at %i px is capped at %s", (width, cap) => {
    installViewport(width);
    const { container } = render(
      <DatasetColumnValuePicker
        fieldType="string"
        value=""
        onChange={vi.fn()}
        property={{ id: "tier", name: "tier" }}
        projectId="d1"
      />,
    );
    expect(getComputedStyle(pickerBox(container)).maxWidth).toBe(cap);
  });

  it("a collaboration value takes the row's width on a phone", () => {
    installViewport(390);
    const { container } = render(
      <DatasetColumnValuePicker
        fieldType="string"
        value="en"
        onChange={vi.fn()}
        property={{
          id: "lang",
          name: "Language",
          enumValues: ["en"],
          enumLabels: { en: "English" },
        }}
      />,
    );
    const picker = pickerBox(container);
    expect(getComputedStyle(picker).maxWidth).toBe("100%");
    expect(within(picker).getByRole("combobox")).toHaveTextContent("English");
  });
});

describe("phone filter rows stack", () => {
  const PAPER = '.MuiPopover-paper:has([data-filter-panel-action="clear"])';
  const ROW = `${PAPER} .MuiStack-root:has(> button[aria-label^="Remove condition"])`;

  it("puts Column with its remove button, then operator and value, full width", () => {
    expect(PHONE_FILTER_ROW_STYLES[`${ROW} > *`]).toMatchObject({
      flex: "1 1 100%",
      maxWidth: "100%",
      minWidth: 0,
    });
    expect(PHONE_FILTER_ROW_STYLES[`${ROW} > :first-child`]).toMatchObject({
      order: 0,
    });
    expect(
      PHONE_FILTER_ROW_STYLES[
        `${ROW} > button[aria-label^="Remove condition"]`
      ],
    ).toMatchObject({ order: 1, flex: "0 0 auto" });
  });

  it("centres the panel as a sheet inside the screen", () => {
    const paper = PHONE_FILTER_ROW_STYLES[PAPER];
    expect(paper.left).toBe("12px !important");
    expect(paper.maxWidth).toBe("calc(100vw - 24px)");
  });
});
