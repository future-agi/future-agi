import { afterEach, describe, expect, it } from "vitest";

import cleanDataTableCss from "src/styles/clean-data-table.css?raw";

describe("paused server-side grid styling", () => {
  it("hides AG Grid's literal ERR skeleton while exact continuation is paused", () => {
    expect(cleanDataTableCss).toMatch(
      /\.clean-data-table\.ag-grid-cursor-paused\s+\.ag-skeleton-container[^{]*\{[\s\S]*?visibility:\s*hidden;/,
    );
  });
});

describe("cell tooltip and context menu", () => {
  afterEach(() => {
    document.head.innerHTML = "";
    document.body.innerHTML = "";
  });

  it("hides an open cell tooltip only while a grid menu is open", () => {
    const style = document.createElement("style");
    style.textContent = cleanDataTableCss;
    document.head.appendChild(style);
    // AG Grid appends both popups to the grid's body or the page's.
    document.body.innerHTML = `
      <div class="ag-tooltip-custom ag-popup-child">cell text</div>
      <div class="ag-menu ag-popup-child">Cut Copy</div>`;
    const display = () =>
      getComputedStyle(document.querySelector(".ag-tooltip-custom")).display;

    expect(display()).toBe("none");
    document.querySelector(".ag-menu").remove();
    expect(display()).toBe("block");
  });
});
