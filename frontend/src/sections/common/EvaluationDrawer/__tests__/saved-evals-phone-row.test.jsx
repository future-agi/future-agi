import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import { palette } from "src/theme/palette";
import SavedEvalsList from "../SavedEvalsList";

const SM_UP = "@media(min-width:600px)";
const NAME = "answer-faithfulness-against-retrieved-context-v2";

function renderRow(props = {}, options = {}) {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SavedEvalsList
        evals={[
          {
            id: "e1",
            name: NAME,
            eval_type: "llm",
            template_name: NAME,
            status: "completed",
            mapping: { output: "model_output" },
            eval_required_keys: ["output"],
          },
        ]}
        allColumns={[]}
        {...props}
      />
    </QueryClientProvider>,
    options,
  );
  const row = screen.getByTestId("saved-eval-row");
  const main = row.firstElementChild;
  const name = within(main).getByText(NAME);
  const edit = within(row).getByRole("button", {
    name: "Edit mapping & config",
  });
  const actions = [...main.children].find((c) => c.contains(edit));
  return { row, main, name, nameBox: name.parentElement, actions };
}

// The evaluations drawer gives every button on a phone, the row checkbox
// included, a 44px touch target.
const DRAWER_TOUCH_TARGET = 44;
const TYPE_ICON = 16;
// The app's theme keeps MUI's 8px spacing step.
const appTheme = createTheme({ palette: palette("light") });

// The px the name block leaves for what sits before it on the first line, in
// a 390px phone row.
function reservedBeforeName(nameBox) {
  const basis = rulesOf(nameBox).base?.flex?.split(" ").slice(2).join(" ");
  return 390 - cssPx(basis.replace("100%", "390px"), 390);
}

describe("Saved evals row on a phone", () => {
  it("wraps the row so the actions move below the name", () => {
    const { main, nameBox } = renderRow();
    expect(rulesOf(main).base?.["flex-wrap"]).toBe("wrap");
    // The name takes the first line, next to the type icon only.
    expect(rulesOf(nameBox).base?.flex).toContain("100%");
  });

  it("shows the whole evaluator name instead of cutting it off", () => {
    const { name } = renderRow();
    const base = rulesOf(name).base ?? {};
    expect(base["white-space"]).not.toBe("nowrap");
    expect(base["text-overflow"]).not.toBe("ellipsis");
    expect(base["overflow-wrap"]).toBe("anywhere");
  });

  it("keeps the one-line row from sm up", () => {
    const { main, name, nameBox, actions } = renderRow();
    expect(rulesOf(main)[SM_UP]?.["flex-wrap"]).toBe("nowrap");
    expect(rulesOf(nameBox)[SM_UP]?.flex).toBe("1");
    expect(rulesOf(name)[SM_UP]).toMatchObject({
      "white-space": "nowrap",
      overflow: "hidden",
      "text-overflow": "ellipsis",
    });
    expect(rulesOf(actions)[SM_UP]?.["margin-left"]).toBe("0.0625rem");
  });

  it("keeps the name on the first line beside the drawer's checkbox and type icon, with the badge below", () => {
    const { row, main, nameBox } = renderRow({}, { theme: appTheme });
    expect(
      within(row).getByRole("checkbox", { name: `Select ${NAME}` }),
    ).toBeInTheDocument();
    const gap = cssPx(rulesOf(main).base?.gap, 390);
    const lead = DRAWER_TOUCH_TARGET + gap + TYPE_ICON + gap;
    const reserved = reservedBeforeName(nameBox);
    // Room for the checkbox and icon, so the name does not drop to a line
    // of its own...
    expect(reserved).toBeGreaterThanOrEqual(lead);
    // ...and too little left over for the badge to join them.
    expect(reserved - lead).toBeLessThan(gap);
  });

  it("reserves only the type icon when the row has no checkbox", () => {
    const { row, main, nameBox } = renderRow(
      { selectable: false },
      { theme: appTheme },
    );
    expect(within(row).queryByRole("checkbox")).toBeNull();
    const gap = cssPx(rulesOf(main).base?.gap, 390);
    const reserved = reservedBeforeName(nameBox);
    expect(reserved).toBeGreaterThanOrEqual(TYPE_ICON + gap);
    expect(reserved - (TYPE_ICON + gap)).toBeLessThan(gap);
  });
});
