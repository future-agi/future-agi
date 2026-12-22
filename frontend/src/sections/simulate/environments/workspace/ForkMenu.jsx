import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Divider,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { WORKSPACE_COPY } from "./workspace.constants";
import useSimulationAccess from "../hooks/useSimulationAccess";
import ViewerLock from "../components/ViewerLock";

// The header overflow menu. A regular environment keeps Fork tucked inside the
// overflow; a template-seeded env surfaces Fork inside the Overview card
// instead, so the shell hides this menu for those (renders nothing when locked).
// `onOpenBuildLog` opens the environment's build sandbox log (available to
// viewers too). `onDelete` is supplied only for real backend-backed
// environments (§2 DELETE); forked/template envs have no backend row to remove.
// `onFork` is temporarily unused while the Fork action is commented out below.
export default function ForkMenu({
  onDelete,
  deleteDisabledReason,
  onOpenBuildLog,
  buildLogMeta,
}) {
  const [anchor, setAnchor] = useState(null);
  const { canEdit } = useSimulationAccess();
  const close = () => setAnchor(null);
  // Fork temporarily disabled — re-enable with the MenuItem below.
  // const fork = () => {
  //   close();
  //   onFork();
  // };
  const openBuildLog = () => {
    close();
    onOpenBuildLog?.();
  };
  const del = () => {
    close();
    onDelete?.();
  };

  // Render nothing rather than an empty menu when neither action is present.
  if (!onOpenBuildLog && !onDelete) return null;

  return (
    <>
      <CustomTooltip show title={WORKSPACE_COPY.moreActions} size="small" arrow>
        <IconButton
          size="small"
          aria-label={WORKSPACE_COPY.moreActions}
          onClick={(e) => setAnchor(e.currentTarget)}
          sx={{ color: "text.subtitle" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </CustomTooltip>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 260, mt: 0.5 } } }}
      >
        {onOpenBuildLog && (
          <MenuItem
            onClick={openBuildLog}
            sx={{ alignItems: "flex-start", gap: 1.25, py: 1 }}
          >
            <Iconify
              icon="solar:document-text-linear"
              width={14}
              sx={{ mt: "2px", flexShrink: 0, color: "text.secondary" }}
            />
            <Box flex={1} minWidth={0}>
              <Stack direction="row" alignItems="baseline" spacing={1}>
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: "fontWeightSemiBold",
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  Build log
                </Typography>
                {buildLogMeta && (
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                      flexShrink: 0,
                    }}
                  >
                    {buildLogMeta}
                  </Typography>
                )}
              </Stack>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  whiteSpace: "normal",
                }}
              >
                What the last build ran
              </Typography>
            </Box>
          </MenuItem>
        )}
        {onOpenBuildLog && onDelete && <Divider sx={{ my: 0.5 }} />}
        {/* Fork environment — temporarily commented out.
        <MenuItem onClick={fork} sx={{ alignItems: "flex-start", gap: 1.25, py: 1 }}>
          <Iconify
            icon="solar:copy-linear"
            width={14}
            sx={{ color: "text.subtitle", mt: "2px", flexShrink: 0 }}
          />
          <Box minWidth={0}>
            <Typography sx={{ typography: "s2", fontWeight: "fontWeightSemiBold" }}>
              {WORKSPACE_COPY.fork}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.subtitle", whiteSpace: "normal" }}>
              {WORKSPACE_COPY.forkHint}
            </Typography>
          </Box>
        </MenuItem>
        {onDelete && <Divider sx={{ my: 0.5 }} />}
        */}
        {onDelete && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.delete}>
            <MenuItem
              onClick={del}
              disabled={!canEdit || Boolean(deleteDisabledReason)}
              sx={{ alignItems: "flex-start", gap: 1.25, py: 1 }}
            >
              <Iconify
                icon="solar:trash-bin-trash-linear"
                width={14}
                sx={{ mt: "2px", flexShrink: 0, color: "text.secondary" }}
              />
              <Box minWidth={0}>
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: "fontWeightSemiBold",
                  }}
                >
                  {WORKSPACE_COPY.deleteEnv}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.subtitle",
                    whiteSpace: "normal",
                  }}
                >
                  {canEdit && deleteDisabledReason
                    ? deleteDisabledReason
                    : WORKSPACE_COPY.deleteEnvHint}
                </Typography>
              </Box>
            </MenuItem>
          </ViewerLock>
        )}
      </Menu>
    </>
  );
}

ForkMenu.propTypes = {
  onFork: PropTypes.func,
  onDelete: PropTypes.func,
  deleteDisabledReason: PropTypes.string,
  onOpenBuildLog: PropTypes.func,
  buildLogMeta: PropTypes.string,
};
