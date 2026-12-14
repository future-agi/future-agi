import PropTypes from "prop-types";
import { IconButton, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { REVIEW_COPY } from "./designReview.constants";
import { SwapFade } from "./ReviewLine";

// A removed tool keeps its place in the table, greyed and marked Removed, with
// its own Undo; `note` says what removing it costs.
export default function ToolChip({
  tool,
  source,
  onRemove,
  removed = false,
  onUndo,
  note = null,
}) {
  const action = removed ? onUndo : onRemove;
  return (
    <SwapFade removed={removed}>
      <Tooltip
        arrow
        title={
          removed
            ? [REVIEW_COPY.removed, note].filter(Boolean).join(". ")
            : [tool.description, source].filter(Boolean).join(" · ") ||
              tool.name
        }
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.5}
          sx={{
            pl: 0.875,
            pr: action ? 0.25 : 0.875,
            py: 0.125,
            border: "1px solid",
            borderColor: "divider",
            borderStyle: removed ? "dashed" : "solid",
            borderRadius: 0.75,
            "& .chip-x": { opacity: 0.5 },
            "&:hover .chip-x, &:focus-within .chip-x": { opacity: 1 },
          }}
        >
          <Typography
            component="span"
            sx={{
              typography: "s3",
              color: removed ? "text.secondary" : "text.primary",
            }}
          >
            {tool.name}
          </Typography>
          {removed && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                color: note ? "status.warning.fg" : "text.tertiary",
              }}
            >
              {REVIEW_COPY.removed}
            </Typography>
          )}
          {action && (
            <IconButton
              className={removed ? undefined : "chip-x"}
              size="small"
              aria-label={
                removed
                  ? REVIEW_COPY.undoNamed(tool.name)
                  : REVIEW_COPY.removeNamed(tool.name)
              }
              onClick={action}
              sx={{ p: 0.25, color: "text.tertiary" }}
            >
              <Iconify
                icon={removed ? "solar:undo-left-linear" : "solar:close-linear"}
                width={12}
              />
            </IconButton>
          )}
        </Stack>
      </Tooltip>
    </SwapFade>
  );
}

ToolChip.propTypes = {
  tool: PropTypes.shape({
    name: PropTypes.string.isRequired,
    description: PropTypes.string,
  }).isRequired,
  source: PropTypes.string,
  onRemove: PropTypes.func,
  removed: PropTypes.bool,
  onUndo: PropTypes.func,
  note: PropTypes.string,
};
