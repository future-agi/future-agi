import { dsSize } from "./ds-tokens";

// One table row height for the whole product, from the design-system tokens.
// Every grid and table reads these instead of typing its own number:
// default for a single-line row, twoLine for a name with a line under it.
export const ROW_HEIGHT = dsSize.row;
export const TABLE_HEADER_HEIGHT = dsSize.tableHeader;

// Phones and other touch screens: tappable controls are at least 44px, the
// WCAG 2.5.5 target. Desktop and mouse/trackpad sizing is left alone.
export const TOUCH_TARGET_MEDIA =
  "@media (max-width:600px) and (pointer: coarse)";
export const TOUCH_TARGET_SIZE = 44;
