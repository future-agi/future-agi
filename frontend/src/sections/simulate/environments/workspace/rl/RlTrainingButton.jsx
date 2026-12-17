import PropTypes from "prop-types";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { RL_COPY } from "./rl.constants";
import { accessPollMs } from "./rlPolling";
import useOpenRlSetup from "./useOpenRlSetup";

// The header's way into the RL training drawer; a green dot while a trainer session is running.
export default function RlTrainingButton({ envId, disabledReason = null }) {
  const openRlSetup = useOpenRlSetup();
  // re-check every 30s while a run is live so the dot clears, as the prototype does
  const access = useRlAccess(envId, {
    refetchInterval: (query) => accessPollMs(query.state.data),
  });
  const live = Boolean(
    access.data?.sessions.some((session) => session.status === "running"),
  );

  return (
    // The span lets a disabled button still show why.
    <Tooltip arrow title={disabledReason || ""}>
      <span>
        <Button
          variant="outlined"
          size="small"
          disabled={Boolean(disabledReason)}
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
      </span>
    </Tooltip>
  );
}

RlTrainingButton.propTypes = {
  envId: PropTypes.string.isRequired,
  disabledReason: PropTypes.string,
};
