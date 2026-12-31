// Below 640px the list opens under its row, inside the screen with 16 px
// gutters (SHELL-CONTRACT-1122 section 5), on top of the menu. Popper's own
// measure of the row depends on where the list is mounted, so the shift comes
// from the row's place on the screen.
export const SCREEN_GUTTER = 16;
export const narrowSubmenuOffset =
  (anchorEl) =>
  ({ reference }) => {
    const left = anchorEl?.getBoundingClientRect?.().left ?? reference.x;
    return [SCREEN_GUTTER - left, 4];
  };
