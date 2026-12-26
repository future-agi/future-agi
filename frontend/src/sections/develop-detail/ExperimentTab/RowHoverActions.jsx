import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { isGhostBaseline, useCell } from "./cellContext";
import RunChip from "src/sections/common/Runs/RunChip";
import { runConfigLine, runOpenUrl } from "./leaderboardModel";
import { IterationNameCell } from "./LeaderboardCells";
import RunRowMenu from "./RunRowMenu";

export { sideBySideHref, sideBySideDisabledReason } from "./sideBySide";

const btnSx = {
  height: 26,
  px: 1,
  minWidth: 0,
  typography: "s2",
  whiteSpace: "nowrap",
  bgcolor: "background.paper",
  "&:hover": { bgcolor: "background.paper" },
};

/**
 * EL#30 / MUST 5 / A2-12: row hover (and keyboard focus) shows `Open` and
 * the row's `⋯` at the right edge of the Experiment cell; the `⋯` and
 * right-click hold the rest (Compare side by side, Compare with another
 * run, Make baseline, Compare with previous on the pinned baseline row).
 * Critic r3 #4: they take their own space in the cell (collapsed to 0 px
 * until shown), so the name ends in an ellipsis before them and they never
 * sit on text. Hidden on group rows.
 */
function RowHoverActions({ data, context, menu }) {
  const open = runOpenUrl(context.datasetId, data);
  const isPinned = data.run_id === context.pinnedRunId;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      className={
        isPinned ? "lb-hover-actions lb-hover-base" : "lb-hover-actions"
      }
      data-row-link
      data-testid="lb-row-actions"
      onClick={(e) => e.stopPropagation()}
      sx={{
        flexShrink: 0,
        height: "100%",
        // Collapsed until the row is hovered / focused (LeaderboardGrid
        // opens it). Still focusable, so Tab reveals it through
        // :focus-within.
        maxWidth: 0,
        overflow: "hidden",
        opacity: 0,
        pointerEvents: "none",
        transition: "opacity 120ms",
      }}
    >
      {open ? (
        <CustomTooltip
          show
          title={`Open ${data.label}'s results`}
          size="small"
          arrow
        >
          <Button
            component={RouterLink}
            to={open}
            size="small"
            variant="outlined"
            color="inherit"
            sx={{ ...btnSx, borderColor: "divider" }}
          >
            Open
          </Button>
        </CustomTooltip>
      ) : (
        <Typography typography="s2" color="text.secondary" noWrap>
          No linked experiment
        </Typography>
      )}
      {menu}
    </Stack>
  );
}

RowHoverActions.propTypes = {
  data: PropTypes.object,
  context: PropTypes.object.isRequired,
  menu: PropTypes.node,
};

/** EL#12: `#2B Support Agent v3 · pinned above`, dimmed, no actions. */
function GhostBaselineName({ data }) {
  return (
    <CustomTooltip
      show
      title={`${data.label} is the baseline. It is pinned at the top so every delta reads against it. Click to jump there.`}
      size="small"
      placement="top"
      arrow
      enterDelay={300}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        data-testid="lb-ghost-baseline"
        sx={{ minWidth: 0, height: "100%", opacity: 0.6 }}
      >
        <Box sx={{ flexShrink: 0, display: "inline-flex" }}>
          <RunChip run={data} showName={false} showStatus={false} />
        </Box>
        <Typography
          typography="s2"
          color="text.secondary"
          noWrap
          sx={{ minWidth: 0 }}
        >
          {runConfigLine(data)}
        </Typography>
        <Stack
          direction="row"
          alignItems="center"
          gap={0.25}
          sx={{ flexShrink: 0, color: "text.secondary", typography: "s3" }}
        >
          <Iconify icon="solar:alt-arrow-up-linear" width={13} />
          pinned above
        </Stack>
      </Stack>
    </CustomTooltip>
  );
}

GhostBaselineName.propTypes = { data: PropTypes.object.isRequired };

/**
 * The Experiment column: the name cell + the hover actions; the row's `⋯`
 * (run or experiment menu) is the last hover action (A2-12), so the grid
 * needs no actions column.
 */
export default function NameCellWithActions(params) {
  const { node, data, context } = useCell(params);
  if (isGhostBaseline(node, data, context))
    return <GhostBaselineName data={data} />;
  // IT-R5 G2 P2: the pinned baseline row gets the same actions.
  const withActions = data && !node.group;
  const groupMenu = node.group && context.group === "experiment";
  return (
    <Box
      sx={{
        width: "100%",
        height: "100%",
        minWidth: 0,
        display: "flex",
        alignItems: "center",
        containerType: "inline-size",
        containerName: "lbname",
      }}
    >
      <Box sx={{ minWidth: 0, flex: 1, height: "100%", display: "flex" }}>
        <IterationNameCell {...params} />
      </Box>
      {withActions && (
        <RowHoverActions
          data={data}
          context={context}
          menu={<RunRowMenu {...params} />}
        />
      )}
      {groupMenu && (
        <Stack
          direction="row"
          alignItems="center"
          className="lb-hover-actions"
          data-row-link
          onClick={(e) => e.stopPropagation()}
          sx={{
            flexShrink: 0,
            height: "100%",
            maxWidth: 0,
            overflow: "hidden",
            opacity: 0,
            pointerEvents: "none",
            transition: "opacity 120ms",
          }}
        >
          <RunRowMenu {...params} />
        </Stack>
      )}
    </Box>
  );
}
