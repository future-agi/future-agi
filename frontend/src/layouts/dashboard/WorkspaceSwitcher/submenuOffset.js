// Below 640px the list opens under its row, inside the screen with 16 px
// gutters (SHELL-CONTRACT-1122 section 5), on top of the menu. Popper measures
// the row from the menu paper the list renders in (disablePortal), which is
// itself 16 px in, so the shift comes from the row's place on the screen.
export const SCREEN_GUTTER = 16;
export const narrowSubmenuOffset =
  (anchorEl) =>
  ({ reference }) => {
    const left = anchorEl?.getBoundingClientRect?.().left ?? reference.x;
    return [SCREEN_GUTTER - left, 4];
  };
