// A model list longer than its box shows a soft edge at the bottom until the
// last row is in view, so it reads as scrollable.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import ScrollingWrapper from "../ScrollingWrapper";

const sizes = (scrollHeight, clientHeight) => {
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
    configurable: true,
    get: () => scrollHeight,
  });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get: () => clientHeight,
  });
};

afterEach(() => {
  cleanup();
  delete HTMLElement.prototype.scrollHeight;
  delete HTMLElement.prototype.clientHeight;
});

describe("model list scroll hint", () => {
  it("shows while more rows are below and goes at the end", () => {
    sizes(500, 200);
    render(
      <ScrollingWrapper>
        <div>rows</div>
      </ScrollingWrapper>,
    );
    expect(screen.getByTestId("scroll-hint")).toBeInTheDocument();

    const box = screen.getByText("rows").parentElement;
    box.scrollTop = 300;
    fireEvent.scroll(box);
    expect(screen.queryByTestId("scroll-hint")).toBeNull();
  });

  it("is absent when everything fits", () => {
    sizes(150, 200);
    render(
      <ScrollingWrapper>
        <div>rows</div>
      </ScrollingWrapper>,
    );
    expect(screen.queryByTestId("scroll-hint")).toBeNull();
  });
});
