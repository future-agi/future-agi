import PropTypes from "prop-types";
import { Box, Button } from "@mui/material";
import ReviewSection from "./ReviewSection";
import ReviewLine from "./ReviewLine";
import { REVIEW_COPY } from "./designReview.constants";

export const undoActionSx = {
  height: 24,
  px: 1,
  minWidth: 0,
  typography: "s3",
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

export default function RemovedList({ items, editable, busy, onUndo }) {
  if (!items.length) return null;
  return (
    <ReviewSection label={REVIEW_COPY.removed} count={items.length}>
      {items.map((one) => (
        <ReviewLine
          key={one.editId}
          source={one.kindLabel}
          action={
            editable ? (
              <Button
                size="small"
                variant="outlined"
                disabled={busy}
                onClick={() => onUndo(one.editId)}
                aria-label={REVIEW_COPY.undoNamed(one.label)}
                sx={undoActionSx}
              >
                {REVIEW_COPY.undo}
              </Button>
            ) : null
          }
        >
          <Box component="span" sx={{ color: "text.secondary" }}>
            {one.label}
          </Box>
        </ReviewLine>
      ))}
    </ReviewSection>
  );
}

RemovedList.propTypes = {
  items: PropTypes.arrayOf(
    PropTypes.shape({
      editId: PropTypes.string.isRequired,
      kindLabel: PropTypes.string,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  editable: PropTypes.bool,
  busy: PropTypes.bool,
  onUndo: PropTypes.func.isRequired,
};
