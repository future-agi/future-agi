// The checkbox column of a hover-select table (the box shows on hover or
// once a row is selected): just the box's own room (an 18 px icon with 4 px
// padding, 2 px in from the edge), so the first column starts right after
// it. Never 0: the grid reads a width of 0 as unset and falls back to its
// 100 px string-column width, which left a blank gutter before Name.
export const HOVER_CHECK_WIDTH = 28;
