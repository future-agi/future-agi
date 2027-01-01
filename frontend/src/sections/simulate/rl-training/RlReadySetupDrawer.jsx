import PropTypes from "prop-types";
import { Box, Stack } from "@mui/material";
import { useReadyRlAccess } from "src/api/rl-training/rlAccess";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { RlDrawerHeader } from "src/sections/simulate/environments/workspace/rl/RlTrainingDrawer";
import RlTrainingGuide from "src/sections/simulate/environments/workspace/rl/RlTrainingGuide";
import { RL_COPY } from "src/sections/simulate/environments/workspace/rl/rl.constants";
import { RlTabError } from "src/sections/simulate/environments/workspace/rl/runView/RlTabStates";

export default function RlReadySetupDrawer({ open, group, onClose }) {
  const { canEdit } = useSimulationAccess();
  const effectiveOpen = Boolean(open && canEdit);
  const access = useReadyRlAccess(group?.suiteReleaseId, {
    enabled: effectiveOpen,
  });
  if (!canEdit) return null;
  return (
    <SideDrawer
      open={effectiveOpen}
      onClose={onClose}
      width={{ xs: "100%", md: 640 }}
      hideClose
    >
      <Stack
        role="dialog"
        aria-label={RL_COPY.title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <RlDrawerHeader onClose={onClose} />
        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}>
          {access.isLoadingError ? (
            <RlTabError
              title={RL_COPY.loadError}
              error={access.error}
              onRetry={() => access.refetch()}
            />
          ) : (
            <RlTrainingGuide
              env={{ id: "", name: group?.environmentName ?? "" }}
              access={access.data}
              loading={access.isPending}
              ready
            />
          )}
        </Box>
      </Stack>
    </SideDrawer>
  );
}

RlReadySetupDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  group: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
