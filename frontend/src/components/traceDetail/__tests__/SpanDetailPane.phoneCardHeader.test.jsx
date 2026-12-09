import React from "react";
import { describe, it, expect } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";
import { cssAtWidth } from "./phoneWidth.helpers";

// In the trace drawer at 390 px the span pane is about 200 px wide. There the
// Input / Output card header used to clip its controls ("Markdown Raw YAML
// Tre", Copy and the chevron hidden) and the span name read "ope…". jsdom has
// no layout, so these tests pin the styles the fix sets at each window width
// (phoneWidth.helpers reads the emotion rules that apply at that width).

const START = "2026-11-27T04:48:39.000Z";
const span = {
  id: "6f3126bb8c2be95f",
  trace: "trace-1",
  name: "openai.chat",
  start_time: START,
  latency_ms: 1600,
  input: "App crashes on login",
  output: "Category: bug. Priority: high.",
};

const renderPane = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{ observation_span: span }}
        allSpans={[{ observation_span: span, children: [] }]}
        traceStartTime={START}
        projectId="project-1"
        onClose={() => {}}
        onAction={() => {}}
      />
    </QueryClientProvider>,
  );

// The header of the card titled `title` and its control group (toggles,
// Copy and chevron) and toggle row.
const cardParts = (title) => {
  const heading = screen
    .getAllByText(title)
    .find((el) => el.closest('[data-search-skip="true"]'));
  expect(heading).toBeDefined();
  const header = heading.closest('[data-search-skip="true"]');
  const markdown = within(header).getByRole("button", { name: "Markdown" });
  const toggles = markdown.parentElement;
  const group = toggles.parentElement;
  expect(group.parentElement).toBe(header);
  return { header, group, toggles };
};

const spanName = () => screen.getByText("openai.chat");

describe("span pane card header and span name at phone width", () => {
  it("lets the card controls shrink and the view toggles wrap inside the card at 390", () => {
    renderPane();
    for (const title of ["Input", "Output"]) {
      const { header, group, toggles } = cardParts(title);
      expect(cssAtWidth(header, "flex-wrap", 390)).toBe("wrap");
      expect(cssAtWidth(group, "flex-shrink", 390)).toBe("1");
      expect(cssAtWidth(group, "min-width", 390)).toBe("0");
      expect(cssAtWidth(group, "max-width", 390)).toBe("100%");
      expect(cssAtWidth(toggles, "flex-wrap", 390)).toBe("wrap");
      expect(cssAtWidth(toggles, "min-width", 390)).toBe("0");
    }
  });

  it("keeps every view toggle, Copy and the chevron in the card header", () => {
    renderPane();
    for (const title of ["Input", "Output"]) {
      const { header, group } = cardParts(title);
      for (const label of ["Markdown", "Raw", "YAML", "Tree"]) {
        expect(
          // YAML and Tree need JSON; their tooltip names them "… needs JSON".
          within(group).getByRole("button", { name: new RegExp(`^${label}`) }),
        ).toBeInTheDocument();
      }
      expect(
        within(group).getByRole("button", { name: "Copy" }),
      ).toBeInTheDocument();
      expect(group.lastElementChild).toHaveAttribute(
        "class",
        expect.stringContaining("iconify"),
      );
      expect(header).toContainElement(group);
    }
  });

  it("keeps the card controls on one unshrinking line at 1440 as before", () => {
    renderPane();
    const { group, toggles } = cardParts("Input");
    expect(cssAtWidth(group, "flex-shrink", 1440)).toBe("0");
    expect(cssAtWidth(group, "margin-left", 1440)).toBe("auto");
    expect(cssAtWidth(group, "min-width", 1440)).toBe("");
    expect(cssAtWidth(toggles, "flex-wrap", 1440)).toBe("");
  });

  it("shows the span name in full at 390, moving Actions below it when needed", () => {
    renderPane();
    const name = spanName();
    expect(name).toHaveTextContent(/^openai\.chat$/);
    expect(cssAtWidth(name, "white-space", 390)).toBe("normal");
    expect(cssAtWidth(name, "overflow-wrap", 390)).toBe("anywhere");
    expect(cssAtWidth(name, "text-overflow", 390)).toBe("clip");

    // The name box sizes to its content, so the row wraps the Actions group
    // onto the next line instead of squeezing the name.
    const actions = screen.getByRole("button", { name: "Actions" });
    const nameBox = name.parentElement.parentElement;
    const row = nameBox.parentElement;
    expect(row).toContainElement(actions);
    expect(cssAtWidth(row, "flex-wrap", 390)).toBe("wrap");
    expect(cssAtWidth(nameBox, "flex-basis", 390)).toBe("auto");
    expect(cssAtWidth(nameBox, "min-width", 390)).toBe("0");
  });

  it("keeps the one-line span header at 1440 as before", () => {
    renderPane();
    const name = spanName();
    expect(cssAtWidth(name, "white-space", 1440)).toBe("nowrap");
    expect(cssAtWidth(name, "text-overflow", 1440)).toBe("ellipsis");
    const nameBox = name.parentElement.parentElement;
    expect(cssAtWidth(nameBox.parentElement, "flex-wrap", 1440)).toBe("");
  });
});
