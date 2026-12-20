import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import TaskHeader from "../components/TaskHeader";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// jsdom has no layout, so these read the style rules the header renders for a
// given viewport width: top-level rules always apply, @media rules only when
// their min/max-width matches. Later rules win, as emotion appends in order.
function mediaApplies(mediaText, width) {
  const min = mediaText.match(/min-width:\s*([\d.]+)px/);
  const max = mediaText.match(/max-width:\s*([\d.]+)px/);
  return (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
}

function stylesAt(element, width) {
  const out = {};
  const visit = (rules, applies) => {
    Array.from(rules).forEach((rule) => {
      if (rule.media && rule.cssRules) {
        visit(
          rule.cssRules,
          applies && mediaApplies(rule.media.mediaText, width),
        );
        return;
      }
      if (!applies || !rule.selectorText) return;
      let matches = false;
      try {
        matches = element.matches(rule.selectorText);
      } catch {
        matches = false;
      }
      if (!matches) return;
      Array.from(rule.style).forEach((prop) => {
        out[prop] = rule.style.getPropertyValue(prop);
      });
    });
  };
  Array.from(document.styleSheets).forEach((sheet) =>
    visit(sheet.cssRules, true),
  );
  return out;
}

const renderHeader = (name = "Reply quality sweep") =>
  render(
    <TaskHeader
      mode="edit"
      name={name}
      projectName="support-bot-d-mwwzp1cm"
      status="completed"
      actions={<button type="button">Re-run</button>}
      onNameChange={() => {}}
      selectionSummary={<span>Saved selection</span>}
    />,
  );

const parts = (name = "Reply quality sweep") => {
  const title = screen.getByRole("heading", { name });
  const breadcrumbs = title.closest("nav");
  const titleGroup = breadcrumbs.parentElement;
  const actions = screen.getByRole("button", { name: "Re-run" }).parentElement;
  return { title, breadcrumbs, titleGroup, actions };
};

describe("task detail header at phone width", () => {
  it("wraps the task name by words instead of letter by letter", () => {
    renderHeader();
    const { title, breadcrumbs } = parts();
    // Spaces are the first break points; a word is split only when it alone
    // is wider than the line.
    const phone = stylesAt(title, 390);
    expect(phone["overflow-wrap"]).toBe("anywhere");
    // The breadcrumb gets its own full-width line, so the name is not
    // squeezed to the width of one letter by the chips beside it.
    expect(stylesAt(breadcrumbs, 390)["flex-basis"]).toBe("100%");
  });

  it("keeps a long task name with no spaces inside a 390 px line", () => {
    const name =
      "eval_customer_support_bot_production_hallucination_v2_long_run";
    renderHeader(name);
    const { title } = parts(name);
    // break-word leaves the whole name as the narrowest the line can get, so
    // the name and its Rename button run off the screen; anywhere lets it
    // shrink to the line and split there.
    expect(stylesAt(title, 390)["overflow-wrap"]).toBe("anywhere");
  });

  it("puts the status chip on its own line above the actions", () => {
    renderHeader();
    const { titleGroup, actions } = parts();
    expect(titleGroup).toContainElement(screen.getByText("Completed"));
    expect(titleGroup).not.toContainElement(actions);
    const phone = stylesAt(titleGroup, 390);
    expect(phone["flex-wrap"]).toBe("wrap");
    expect(phone["flex-basis"]).toBe("100%");
  });

  it("keeps the wide-screen header layout unchanged", () => {
    renderHeader();
    const { title, breadcrumbs, titleGroup } = parts();
    expect(stylesAt(title, 1440)["overflow-wrap"]).toBe("anywhere");
    expect(stylesAt(breadcrumbs, 1440)["flex-basis"]).toBeUndefined();
    const wide = stylesAt(titleGroup, 1440);
    expect(wide["flex-wrap"]).toBeUndefined();
    expect(wide["flex-basis"]).toBeUndefined();
    expect(wide.flex).toBe("1");
  });
});
