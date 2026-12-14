import React, { useState } from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it } from "vitest";
import SideDrawer, { SIDE_DRAWER_WIDTHS } from "./index";

const paperOf = (name) => screen.getByText(name).closest(".MuiDrawer-paper");

const originalWidth = window.innerWidth;
afterEach(() => {
  window.innerWidth = originalWidth;
});

describe("SideDrawer", () => {
  it("has the DS presets 480 / 640 / 960", () => {
    expect(SIDE_DRAWER_WIDTHS).toEqual({ sm: 480, md: 640, lg: 960 });
  });

  it.each([
    ["sm", "480px"],
    ["md", "640px"],
    ["lg", "960px"],
  ])(
    "size %s is %s wide, right-anchored and capped at the viewport",
    (size, px) => {
      render(
        <SideDrawer open size={size} onClose={() => {}}>
          body {size}
        </SideDrawer>,
      );
      const paper = paperOf(`body ${size}`);
      expect(paper).toHaveClass("MuiDrawer-paperAnchorRight");
      expect(paper).toHaveAttribute("data-side-drawer-size", size);
      expect(paper).toHaveAttribute("role", "dialog");
      const style = getComputedStyle(paper);
      expect(style.width).toBe(px);
      expect(style.maxWidth).toBe("100vw");
      expect(style.minWidth).toBe("");
    },
  );

  it("fits a 390px phone viewport: no minimum width wider than the screen", () => {
    window.innerWidth = 390;
    window.dispatchEvent(new Event("resize"));
    render(
      <SideDrawer open size="md" onClose={() => {}}>
        phone
      </SideDrawer>,
    );
    const style = getComputedStyle(paperOf("phone"));
    expect(style.maxWidth).toBe("100vw");
    expect(["", "0", "0px", "auto"]).toContain(style.minWidth);
  });

  it("keeps the page visible behind it (transparent backdrop)", () => {
    render(
      <SideDrawer open onClose={() => {}}>
        scrim
      </SideDrawer>,
    );
    const backdrop = screen
      .getByText("scrim")
      .closest(".MuiDrawer-root")
      .querySelector(".MuiBackdrop-root");
    expect(backdrop.style.backgroundColor).toBe("transparent");
  });

  it("ignores an anchor override: side drawers are always on the right", () => {
    render(
      <SideDrawer open anchor="left" onClose={() => {}}>
        anchored
      </SideDrawer>,
    );
    expect(paperOf("anchored")).toHaveClass("MuiDrawer-paperAnchorRight");
  });

  it("merges caller paper styles after the preset", () => {
    render(
      <SideDrawer
        open
        onClose={() => {}}
        PaperProps={{ sx: { padding: "8px" } }}
      >
        merged
      </SideDrawer>,
    );
    const style = getComputedStyle(paperOf("merged"));
    expect(style.padding).toBe("8px");
    expect(style.width).toBe("480px");
  });

  function Nested({ onDone }) {
    const [outer, setOuter] = useState(false);
    const [inner, setInner] = useState(false);
    return (
      <>
        <button onClick={() => setOuter(true)}>open outer</button>
        <SideDrawer open={outer} onClose={() => setOuter(false)} size="md">
          <button onClick={() => setInner(true)}>open inner</button>
          <button onClick={() => setOuter(false)}>close outer</button>
        </SideDrawer>
        <SideDrawer open={inner} onClose={() => setInner(false)} size="lg">
          <button onClick={() => setInner(false)}>close inner</button>
          <button onClick={onDone}>inner body</button>
        </SideDrawer>
      </>
    );
  }
  Nested.propTypes = { onDone: PropTypes.func };

  it("hides the drawer below a nested one and restores focus to each opener", async () => {
    render(<Nested onDone={() => {}} />);
    const pageOpener = screen.getByText("open outer");
    pageOpener.focus();
    fireEvent.click(pageOpener);

    const innerOpener = await screen.findByText("open inner");
    innerOpener.focus();
    fireEvent.click(innerOpener);
    await screen.findByText("inner body");

    // The outer drawer is covered (hidden) while the inner one is open.
    const outerRoot = innerOpener.closest(".MuiDrawer-root");
    expect(getComputedStyle(outerRoot).pointerEvents).toBe("none");

    await act(async () => {
      fireEvent.click(screen.getByText("close inner"));
    });
    expect(document.activeElement).toBe(innerOpener);
    expect(getComputedStyle(outerRoot).pointerEvents).not.toBe("none");

    await act(async () => {
      fireEvent.click(screen.getByText("close outer"));
    });
    expect(document.activeElement).toBe(pageOpener);
  });
});
