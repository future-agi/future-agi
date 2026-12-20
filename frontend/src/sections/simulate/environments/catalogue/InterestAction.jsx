import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ViewerLock from "../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { BTN_SX, T12 } from "../buildDrawer/drawerStyles";

/**
 * Shared demand-signal action for non-runnable catalogue entries.
 * Renders a non-interactive `role="status"` confirmation once noted,
 * or a `ViewerLock`-guarded button before the user requests support.
 */
export default function InterestAction({
  entryKey,
  userRequested = false,
  interestCount = 0,
  canEdit = true,
  isRequesting = false,
  variant = "outlined",
  color = "inherit",
  sx,
  onRequestInterest,
}) {
  if (userRequested) {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.5}
        role="status"
        sx={{
          minHeight: 28,
          px: 0.5,
          minWidth: 0,
          ...sx,
        }}
      >
        <Iconify
          icon="solar:check-circle-linear"
          width={14}
          sx={{ color: "status.success.fg", flexShrink: 0 }}
        />
        <Typography
          component="span"
          sx={{
            ...T12,
            fontWeight: 500,
            color: "text.secondary",
            whiteSpace: "nowrap",
          }}
        >
          Thanks, noted
        </Typography>
        {interestCount > 0 && (
          <Box
            component="span"
            sx={{
              ...T12,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
              whiteSpace: "nowrap",
            }}
          >
            {`· ${interestCount}`}
          </Box>
        )}
      </Stack>
    );
  }

  return (
    <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
      <Button
        size="small"
        variant={variant}
        color={color}
        disabled={!canEdit || isRequesting}
        onClick={() => onRequestInterest(entryKey)}
        sx={{
          ...BTN_SX,
          minWidth: 0,
          ...(variant === "outlined" && { borderColor: "divider" }),
          whiteSpace: "nowrap",
          ...sx,
        }}
      >
        {isRequesting ? "Noting…" : "Tell us you need this"}
      </Button>
    </ViewerLock>
  );
}

InterestAction.propTypes = {
  entryKey: PropTypes.string.isRequired,
  userRequested: PropTypes.bool,
  interestCount: PropTypes.number,
  canEdit: PropTypes.bool,
  isRequesting: PropTypes.bool,
  variant: PropTypes.oneOf(["outlined", "contained", "text"]),
  color: PropTypes.string,
  sx: PropTypes.object,
  onRequestInterest: PropTypes.func.isRequired,
};
