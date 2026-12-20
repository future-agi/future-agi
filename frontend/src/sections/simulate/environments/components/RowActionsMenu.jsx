import PropTypes from "prop-types";
import { Menu, MenuItem, ListItemIcon, ListItemText } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  ENV_STATUS,
  ROW_ACTION_LABEL,
  AWAITING_APPROVAL_TOOLTIP,
  BUILDING_TOOLTIP,
  STALE_BUILD_TOOLTIP,
  READING_AGENT_TOOLTIP,
  READING_SOURCES_TOOLTIP,
  APPLYING_SOURCES_TOOLTIP,
  ADDING_SOURCES_TOOLTIP,
  SOURCE_FAILED_TOOLTIP,
  NEEDS_REVIEW_TOOLTIP,
} from "../myEnvironments.constants";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import useSimulationAccess from "../hooks/useSimulationAccess";
import ViewerLock from "./ViewerLock";

// Icon sits tight against the label — a bare icon width plus one step of margin,
// not MUI's default 56px list-icon gutter.
const ICON_SX = { minWidth: 0, mr: 1 };

export default function RowActionsMenu({
  menuFor,
  onClose,
  onOpen,
  onRun,
  onDeleteRequest,
}) {
  const active = menuFor?.row;
  const { canEdit, canRun } = useSimulationAccess();
  // Nothing to run yet: it's being built, reading sources, waiting on review,
  // or timed out with no build progress.
  const isStaleBuild = Boolean(active?.staleBuild);
  const unbuilt =
    isStaleBuild ||
    [
      ENV_STATUS.AWAITING_APPROVAL,
      ENV_STATUS.NEEDS_INPUT,
      ENV_STATUS.NEEDS_REVIEW,
      ENV_STATUS.READING,
      ENV_STATUS.READING_SOURCES,
      ENV_STATUS.APPLYING_SOURCES,
      ENV_STATUS.ADDING_SOURCES,
      ENV_STATUS.SOURCE_FAILED,
      ENV_STATUS.BUILDING,
      ENV_STATUS.FINALIZING,
      ENV_STATUS.CANCELLING,
    ].includes(active?.status);
  const unbuiltTooltip = isStaleBuild
    ? STALE_BUILD_TOOLTIP
    : active?.status === ENV_STATUS.AWAITING_APPROVAL
      ? AWAITING_APPROVAL_TOOLTIP
      : active?.status === ENV_STATUS.READING
        ? READING_AGENT_TOOLTIP
        : active?.status === ENV_STATUS.READING_SOURCES
          ? READING_SOURCES_TOOLTIP
          : active?.status === ENV_STATUS.APPLYING_SOURCES
            ? APPLYING_SOURCES_TOOLTIP
            : active?.status === ENV_STATUS.ADDING_SOURCES
              ? ADDING_SOURCES_TOOLTIP
              : active?.status === ENV_STATUS.SOURCE_FAILED
                ? SOURCE_FAILED_TOOLTIP
                : active?.status === ENV_STATUS.NEEDS_REVIEW
                  ? NEEDS_REVIEW_TOOLTIP
                  : BUILDING_TOOLTIP;
  const runLabel =
    active?.runsTotal > 0 && !unbuilt
      ? ROW_ACTION_LABEL.rerun
      : ROW_ACTION_LABEL.run;

  const runItem = (
    <MenuItem
      disabled={unbuilt || !canRun}
      onClick={() => {
        onRun?.(active);
        onClose?.();
      }}
      sx={{ typography: "s2" }}
    >
      <ListItemIcon sx={ICON_SX}>
        <Iconify icon="solar:play-linear" width={16} />
      </ListItemIcon>
      <ListItemText
        primary={runLabel}
        primaryTypographyProps={{ sx: { typography: "s2" } }}
      />
    </MenuItem>
  );

  return (
    <Menu
      anchorEl={menuFor?.anchorEl}
      open={!!menuFor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { minWidth: 200 } } }}
    >
      <MenuItem
        onClick={() => {
          onOpen?.(active);
          onClose?.();
        }}
        sx={{ typography: "s2" }}
      >
        <ListItemIcon sx={ICON_SX}>
          <Iconify
            icon={
              isStaleBuild
                ? "solar:restart-linear"
                : "solar:arrow-right-linear"
            }
            width={16}
          />
        </ListItemIcon>
        <ListItemText
          primary={
            isStaleBuild ? ROW_ACTION_LABEL.retryBuild : ROW_ACTION_LABEL.open
          }
          primaryTypographyProps={{ sx: { typography: "s2" } }}
        />
      </MenuItem>
      {unbuilt || !canRun ? (
        <CustomTooltip
          show
          arrow
          placement="left"
          size="small"
          title={!unbuilt ? WORKSPACE_COPY.viewer.run : unbuiltTooltip}
        >
          <span>{runItem}</span>
        </CustomTooltip>
      ) : (
        runItem
      )}
      {!active?.benchmarkRelease?.isLocked && (
        <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.delete}>
          <MenuItem
            disabled={!canEdit}
            onClick={() => {
              onDeleteRequest?.(active);
              onClose?.();
            }}
            sx={{ typography: "s2" }}
          >
            <ListItemIcon sx={ICON_SX}>
              <Iconify icon="solar:trash-bin-trash-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary={ROW_ACTION_LABEL.delete}
              primaryTypographyProps={{
                sx: { typography: "s2" },
              }}
            />
          </MenuItem>
        </ViewerLock>
      )}
    </Menu>
  );
}

RowActionsMenu.propTypes = {
  menuFor: PropTypes.shape({
    row: PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      status: PropTypes.string,
      runsTotal: PropTypes.number,
      benchmarkRelease: PropTypes.shape({ isLocked: PropTypes.bool }),
    }),
    anchorEl: PropTypes.object,
  }),
  onClose: PropTypes.func,
  onOpen: PropTypes.func,
  onRun: PropTypes.func,
  onDeleteRequest: PropTypes.func,
};
