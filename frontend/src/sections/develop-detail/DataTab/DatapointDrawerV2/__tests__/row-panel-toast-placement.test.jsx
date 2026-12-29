import React, { useRef } from "react";
import PropTypes from "prop-types";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { measureToastRoom } from "src/components/snackbar/toastPlacement";
import { useRowPanelClearsToasts } from "../rowPanelToasts";

// A 1440 px window: content from x = 240, the open Row panel docked at its
// right edge (x 801 to 1440, top to bottom), the toast column bottom right.
const PLACE = { right: 16, lift: 0, edge: 1424, start: 256 };
const PANEL = {
  left: 801,
  right: 1440,
  top: 0,
  bottom: window.innerHeight,
  width: 639,
  height: window.innerHeight,
  x: 801,
  y: 0,
};

const Slot = ({ open }) => {
  const ref = useRef(null);
  useRowPanelClearsToasts(ref);
  return (
    <div ref={ref}>
      <div data-testid="grid" />
      {open ? <div data-testid="row-panel" /> : null}
    </div>
  );
};
Slot.propTypes = { open: PropTypes.bool };

const placeWithPanel = () => {
  screen.getByTestId("row-panel").getBoundingClientRect = () => PANEL;
  return measureToastRoom(PLACE, document, window);
};

afterEach(cleanup);

it("moves the undo toast left of the open Row panel", () => {
  render(<Slot open />);
  const spot = placeWithPanel();
  // Right edge 16 px left of the panel: the toast never covers it.
  expect(spot.edge).toBe(PANEL.left - 16);
  expect(spot.over).toBeUndefined();
  expect(spot.room).toBe(PANEL.left - 16 - PLACE.start);
});

it("keeps the toast clear of a Row panel that opens after the first render", () => {
  const { rerender } = render(<Slot open={false} />);
  rerender(<Slot open />);
  expect(placeWithPanel().edge).toBe(PANEL.left - 16);
});

it("leaves the toast bottom right while no Row panel is open", () => {
  render(<Slot open={false} />);
  expect(measureToastRoom(PLACE, document, window).edge).toBe(PLACE.edge);
});
