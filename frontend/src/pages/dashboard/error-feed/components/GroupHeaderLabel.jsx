import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  clickable,
  focusRing,
} from "src/sections/simulate-v2/components/clickable";

/* "{Name} · N {things}" — the label on a list's group row. No band fill;
   the name is a link to what the group is, the count quiet beside it.
   Error Feed groups issues by project with it; Epochs groups by environment.
   With onToggle the group folds: a chevron leads the row and the rest of the
   row toggles it too (the list wires that); the name still opens the group. */
export default function GroupHeaderLabel({
  name,
  count,
  noun,
  openHint,
  onOpen,
  open = true,
  onToggle,
}) {
  const [one, many] = noun;
  const openName = onOpen
    ? (e) => {
        e?.stopPropagation?.();
        onOpen();
      }
    : undefined;
  return (
    <Stack direction="row" alignItems="center" gap={0.75}>
      {onToggle && (
        <Box
          {...clickable(
            (e) => {
              e?.stopPropagation?.();
              onToggle();
            },
            {
              label: `${open ? "Collapse" : "Expand"} ${name}`,
              expanded: open,
            },
          )}
          sx={{
            ...focusRing,
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            width: 20,
            height: 20,
            ml: -0.5,
            borderRadius: "4px",
            color: "text.secondary",
            cursor: "pointer",
            "&:hover": { bgcolor: "action.hover", color: "text.primary" },
          }}
        >
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={14}
            sx={{
              transition: "transform 150ms ease",
              transform: open ? "none" : "rotate(-90deg)",
            }}
          />
        </Box>
      )}
      <Tooltip describeChild arrow placement="top-start" title={openHint}>
        <Typography
          component="span"
          {...clickable(openName, { role: "link" })}
          sx={{
            ...focusRing,
            typography: "s2",
            fontWeight: 500,
            color: "text.primary",
            cursor: "pointer",
            "&:hover": { textDecoration: "underline" },
          }}
        >
          {name}
        </Typography>
      </Tooltip>
      <Typography
        component="span"
        sx={{
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {`· ${count} ${count === 1 ? one : many}`}
      </Typography>
    </Stack>
  );
}
GroupHeaderLabel.propTypes = {
  name: PropTypes.string,
  count: PropTypes.number,
  noun: PropTypes.arrayOf(PropTypes.string).isRequired,
  openHint: PropTypes.string,
  onOpen: PropTypes.func,
  open: PropTypes.bool,
  onToggle: PropTypes.func,
};
