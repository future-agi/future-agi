// AG Grid reports a row click even when the click landed on a button inside
// the row (React's stopPropagation does not reach its native listener), so a
// row's own controls would also open the row's drawer. A disabled button takes no
// click at all and hands it to what is around it, so a cell that holds only controls
// can say so itself with data-row-controls.
const onControl = (target) =>
  Boolean(
    target?.closest?.(
      'button, a, [role="menu"], [role="menuitem"], input, [data-row-controls]',
    ),
  );

// AG Grid tells of a click only some time after it. The press may have redrawn
// the control by then: an icon draws its shapes anew with every render, and the
// shape that was pressed stands in no button any more. So a grid looks at each
// click while it happens (onClickCapture).
const controlClicks = new WeakSet();

export function noteClick({ nativeEvent }) {
  if (onControl(nativeEvent.target)) controlClicks.add(nativeEvent);
}

export function fromControl(event) {
  const click = event?.event;
  return controlClicks.has(click) || onControl(click?.target);
}

// Enter or Space on a focused cell opens its row, as a click would; on a
// control inside the cell (a button, a link) the key is the control's.
export function opensRow(event) {
  const key = event?.event?.key;
  return (key === "Enter" || key === " ") && !fromControl(event);
}
