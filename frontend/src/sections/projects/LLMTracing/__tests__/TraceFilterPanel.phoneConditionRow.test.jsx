import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import TraceFilterPanel, { phonePickerMaxHeight } from "../TraceFilterPanel";

// Observe Filters on a phone (below sm). An empty condition row used to keep
// property, operator, value and remove on one line: at 360 the empty value box
// ("Select property first") was squeezed to about 24px with its text spilling
// out, and the property picker (480px wide) ran past the screen.
// jsdom has no layout and ignores @media, so this reads the generated rules
// per media query and works out the picker's width at 360 and 390.

const PHONE = "@media(max-width:599.95px)";
const SM_UP = "@media(min-width:600px)";
const PHONE_WIDTHS = [360, 390];

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

const properties = [
  { id: "model", name: "Model", category: "system", type: "string" },
  { id: "latency", name: "Latency", category: "system", type: "number" },
];

const renderEmptyRow = () => {
  const anchorEl = document.createElement("button");
  document.body.appendChild(anchorEl);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <TraceFilterPanel
        anchorEl={anchorEl}
        open
        onClose={vi.fn()}
        onApply={vi.fn()}
        currentFilters={[]}
        properties={properties}
        showQueryTab={false}
        skipDynamicProperties
      />
    </QueryClientProvider>,
  );
  const empty = screen.getByRole("button", { name: "Select property first" });
  const row = empty.parentElement;
  const property = row.firstElementChild;
  const operator = screen
    .getByRole("combobox", { name: "Condition 1 operator" })
    .closest(".MuiInputBase-root");
  const remove = screen.getByRole("button", { name: "Remove condition 1" });
  return { row, empty, property, operator, remove };
};

describe("Observe filter condition row on a phone", () => {
  it("gives property and operator a full line each, so the empty value is not squeezed", () => {
    const { row, property, operator, empty, remove } = renderEmptyRow();
    expect(rulesOf(property)[PHONE]?.["flex-basis"]).toBe("100%");
    expect(rulesOf(operator)[PHONE]?.flex).toBe("1 1 100%");
    expect(rulesOf(operator)[PHONE]?.["min-width"]).toBe("0");
    // The value takes the last line with only the remove button beside it.
    expect(rulesOf(empty).base.flex).toBe("1");
    expect(rulesOf(remove).base["flex-shrink"]).toBe("0");
    expect(rulesOf(row).base["flex-wrap"]).toBe("wrap");
    const children = [...row.children];
    expect(children.indexOf(empty)).toBe(children.indexOf(remove) - 1);
  });

  it("keeps the empty-state text inside its box and clear of the remove button", () => {
    const { empty } = renderEmptyRow();
    const phone = rulesOf(empty)[PHONE];
    expect(phone).toBeDefined();
    expect(phone["min-width"]).toBe("0");
    expect(phone.overflow).toBe("hidden");
    expect(phone["white-space"]).toBe("nowrap");
    expect(phone["text-overflow"]).toBe("ellipsis");
  });

  it.each(PHONE_WIDTHS)(
    "fits the property picker inside a %ipx screen with a gap at each edge",
    async (viewport) => {
      const { property } = renderEmptyRow();
      fireEvent.click(property);
      const search = await screen.findByPlaceholderText("Search properties...");
      const paper = search.closest(".MuiPaper-root");
      const rules = rulesOf(paper);
      const width = cssPx(rules.base.width, viewport);
      const maxWidth = cssPx(rules[PHONE]?.["max-width"] ?? "none", viewport);
      const used = Number.isNaN(maxWidth) ? width : Math.min(width, maxWidth);
      expect(used).toBeLessThanOrEqual(viewport - 24);
    },
  );

  it("leaves sm and up as they were", () => {
    const { property, operator, empty } = renderEmptyRow();
    const prop = rulesOf(property);
    expect(prop.base.flex).toBe("1 1 150px");
    expect(prop.base["max-width"]).toBe("100%");
    expect(prop[SM_UP]?.["max-width"]).toBe("180px");
    const op = rulesOf(operator);
    expect(op.base.flex).toBe("0 1 128px");
    expect(op.base["min-width"]).toBe("90px");
    expect(op[SM_UP]?.["max-width"]).toBe("150px");
    expect(rulesOf(empty)[SM_UP]).toBeUndefined();
  });

  it("fits a picker opened low on a short phone screen above the bottom edge", () => {
    // A second stacked row on a 390x605 screen: trigger at y 273..301.
    const trigger = { top: 273, bottom: 301 };
    const height = phonePickerMaxHeight(trigger, 605);
    expect(trigger.bottom + height).toBeLessThanOrEqual(605 - 12);
    // A trigger near the bottom gets the room above it (Popper flips there).
    const low = { top: 540, bottom: 568 };
    const above = phonePickerMaxHeight(low, 605);
    expect(low.top - above).toBeGreaterThanOrEqual(12);
    // Never taller than the 380px desktop cap.
    expect(phonePickerMaxHeight({ top: 60, bottom: 88 }, 844)).toBe(380);
  });
});
