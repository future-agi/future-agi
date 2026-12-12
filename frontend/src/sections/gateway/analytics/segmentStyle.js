// The segmented control the other G-2 pages use (components/SegmentedFilter):
// 32px tall, 6px radius on the outer corners, sentence-case labels.
export const SEGMENT_SX = {
  "& .MuiToggleButton-root": {
    height: 32,
    px: 1.5,
    py: 0,
    typography: "s2",
    textTransform: "none",
    borderRadius: 0,
    borderColor: "border.default",
    "&:first-of-type": {
      borderTopLeftRadius: "6px",
      borderBottomLeftRadius: "6px",
    },
    "&:last-of-type": {
      borderTopRightRadius: "6px",
      borderBottomRightRadius: "6px",
    },
    "&.Mui-selected": {
      color: "text.primary",
      backgroundColor: "action.selected",
    },
  },
};
