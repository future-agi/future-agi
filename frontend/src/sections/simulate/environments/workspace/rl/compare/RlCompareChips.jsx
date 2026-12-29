import PropTypes from "prop-types";
import { useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import usePrefersReducedMotion from "../../../components/usePrefersReducedMotion";
import { runColorValue } from "../../runs/runs.constants";
import { RL_COMPARE_COPY, pct } from "../rl.constants";

const COPY = RL_COMPARE_COPY;
const nameOf = (run) => run.name ?? run.id;

// Tinted by the run's place in the comparison, as its chart line, so no two runs share a colour.
const chipSx = (tone) => ({
  // A 30px chip, as the design.
  pl: 1,
  py: "3px",
  minHeight: 30,
  boxSizing: "border-box",
  borderRadius: "6px",
  border: "1px solid",
  borderColor: (theme) => alpha(runColorValue(theme, tone), 0.35),
  bgcolor: (theme) =>
    alpha(
      runColorValue(theme, tone),
      theme.palette.mode === "dark" ? 0.12 : 0.06,
    ),
  minWidth: 0,
});

// The compared runs, baseline first, then Add run (same kind only).
export default function RlCompareChips({
  runs,
  showRewardVersions = false,
  candidates,
  removable,
  full = false,
  onAdd,
  onRemove,
}) {
  const [anchor, setAnchor] = useState(null);
  const reduceMotion = usePrefersReducedMotion();
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ minWidth: 0 }}
    >
      {runs.map((run, index) => {
        const label = `${nameOf(run)} · ${pct(run.trainingRate)}`;
        return (
          <Stack
            key={run.id}
            direction="row"
            alignItems="center"
            spacing={0.75}
            data-testid="rl-compare-chip"
            sx={{ ...chipSx(index + 1), pr: removable ? 0.25 : 1 }}
          >
            <Stack direction="row" minWidth={0}>
              <OverflowTooltip title={label}>
                <Typography
                  noWrap
                  sx={{
                    typography: "s2",
                    fontWeight: "fontWeightSemiBold",
                    maxWidth: 220,
                  }}
                >
                  {nameOf(run)}
                  <Box
                    component="span"
                    sx={{
                      color: "text.secondary",
                      fontWeight: "fontWeightRegular",
                    }}
                  >
                    {` · ${pct(run.trainingRate)}`}
                  </Box>
                </Typography>
              </OverflowTooltip>
              {run.isBaseline && (
                <Typography
                  sx={{ typography: "s2", color: "text.tertiary", ml: 0.75 }}
                >
                  {COPY.baseline}
                </Typography>
              )}
              <Collapse
                orientation="horizontal"
                in={showRewardVersions && run.rewardVersions.length > 0}
                timeout={reduceMotion ? 0 : "auto"}
                unmountOnExit
              >
                <Typography
                  sx={{
                    typography: "s2",
                    color: "text.secondary",
                    whiteSpace: "pre",
                  }}
                >
                  {` · ${COPY.rewardVersions(run.rewardVersions)}`}
                </Typography>
              </Collapse>
            </Stack>
            {removable && (
              <Tooltip arrow title={COPY.remove}>
                <IconButton
                  size="small"
                  aria-label={COPY.removeRun(nameOf(run))}
                  onClick={() => onRemove(run.id)}
                >
                  <Iconify
                    icon="solar:close-linear"
                    width={11}
                    sx={{ color: "text.tertiary" }}
                  />
                </IconButton>
              </Tooltip>
            )}
          </Stack>
        );
      })}
      {candidates.length > 0 && (
        <Tooltip arrow title={full ? COPY.full : ""}>
          <span>
            <Button
              variant="outlined"
              size="small"
              disabled={full}
              onClick={(event) => setAnchor(event.currentTarget)}
              startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
              sx={{
                borderStyle: "dashed",
                borderColor: "divider",
                color: "text.primary",
              }}
            >
              {COPY.addRun}
            </Button>
          </span>
        </Tooltip>
      )}
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        slotProps={{ paper: { sx: { maxWidth: 360, maxHeight: 360 } } }}
      >
        {candidates.map((run) => (
          <MenuItem
            key={run.id}
            onClick={() => {
              onAdd(run.id);
              setAnchor(null);
            }}
            sx={{ gap: 1 }}
          >
            <OverflowTooltip title={nameOf(run)}>
              <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
                {nameOf(run)}
              </Typography>
            </OverflowTooltip>
            <Typography
              sx={{
                typography: "s2",
                color: "text.secondary",
                ml: "auto",
                flexShrink: 0,
              }}
            >
              {pct(run.trainingScore.rate)}
            </Typography>
          </MenuItem>
        ))}
      </Menu>
    </Stack>
  );
}

RlCompareChips.propTypes = {
  // compare/'s runs, baseline first.
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      name: PropTypes.string,
      trainingRate: PropTypes.number,
      isBaseline: PropTypes.bool,
      rewardVersions: PropTypes.arrayOf(PropTypes.string).isRequired,
    }),
  ).isRequired,
  showRewardVersions: PropTypes.bool,
  // Runs of the same kind not in the comparison, as the runs read maps them.
  candidates: PropTypes.array.isRequired,
  // More than two runs in the comparison, so one can go.
  removable: PropTypes.bool.isRequired,
  // As many runs as compare/ takes, so Add run is off.
  full: PropTypes.bool,
  onAdd: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};

// Two chip-shaped bars while the comparison loads.
export function RlCompareChipsSkeleton() {
  return (
    <Stack direction="row" gap={1}>
      {[200, 180].map((width) => (
        <Skeleton
          key={width}
          variant="rounded"
          width={width}
          height={30}
          sx={{ bgcolor: "divider", borderRadius: "6px" }}
        />
      ))}
    </Stack>
  );
}
