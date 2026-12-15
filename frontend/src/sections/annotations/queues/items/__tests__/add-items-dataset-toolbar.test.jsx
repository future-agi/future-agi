import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { DatasetRowSelector } from "../add-items-dialog";

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => ({}),
  useQuery: () => ({ data: undefined, isLoading: false, isFetching: false }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));

function renderDatasetField() {
  render(<DatasetRowSelector onSetSelection={vi.fn()} onSelectAll={vi.fn()} />);
  return screen
    .getByRole("combobox", { name: /dataset/i })
    .closest(".MuiTextField-root");
}

// jsdom does not apply viewport media queries to getComputedStyle. Match the
// generated width queries in CSSOM, in order, on the actual field's classes.
function fieldSizingAtWidth(field, width) {
  const selectors = new Set(Array.from(field.classList, (name) => `.${name}`));
  const sizing = {};
  const readRules = (rules) => {
    for (const rule of rules) {
      if (rule.media) {
        const match = rule.media.mediaText.match(
          /^\((min|max)-width:\s*([\d.]+)px\)$/,
        );
        if (match) {
          const [, bound, pixels] = match;
          if (
            bound === "min" ? width >= Number(pixels) : width <= Number(pixels)
          ) {
            readRules(rule.cssRules);
          }
        }
      } else if (selectors.has(rule.selectorText)) {
        for (const property of ["min-width", "width", "flex"]) {
          const value = rule.style.getPropertyValue(property);
          if (value) sizing[property] = value;
        }
      }
    }
  };

  for (const sheet of document.styleSheets) readRules(sheet.cssRules);
  return sizing;
}

describe("Add Items Dataset toolbar", () => {
  it.each([360, 390])("gives the selector its own row at %ipx", (width) => {
    expect(fieldSizingAtWidth(renderDatasetField(), width)).toEqual({
      "min-width": "0",
      width: "100%",
      flex: "0 1 100%",
    });
  });

  it.each([600, 768, 1440])(
    "retains the existing field sizing at %ipx",
    (width) => {
      expect(fieldSizingAtWidth(renderDatasetField(), width)).toEqual({
        "min-width": "540px",
        flex: "0 1 280px",
      });
    },
  );
});
