import PropTypes from "prop-types";
import { Box, Button } from "@mui/material";
import Iconify from "src/components/iconify";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { RL_COPY } from "./rl.constants";
import useOpenRlSetup from "./useOpenRlSetup";

// The header's way into the RL training drawer; a green dot while a trainer session is running.
export default function RlTrainingButton({ envId }) {
  const openRlSetup = useOpenRlSetup();
  // re-check every 30s while a run is live so the dot clears, as the prototype does
  const access = useRlAccess(envId, {
    refetchInterval: (query) =>
      query.state.data?.sessions?.some((s) => s.status === "running")
        ? 30000
        : false,
  });
  const live = Boolean(
    access.data?.sessions.some((session) => session.status === "running"),
  );

  return (
    <Button
      variant="outlined"
      size="small"
      onClick={openRlSetup}
      startIcon={<Iconify icon="solar:cpu-bolt-linear" width={16} />}
      endIcon={
        live ? (
          <Box
            component="span"
            role="img"
            aria-label="Training run live"
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: "status.success.fg",
            }}
          />
        ) : null
      }
      sx={{
        color: "text.primary",
        borderColor: "divider",
        whiteSpace: "nowrap",
        flexShrink: 0,
      }}
    >
      {RL_COPY.title}
    </Button>
  );
}

RlTrainingButton.propTypes = {
  envId: PropTypes.string.isRequired,
};
