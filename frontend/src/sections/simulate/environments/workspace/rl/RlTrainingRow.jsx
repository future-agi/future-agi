import PropTypes from "prop-types";
import {
  Box,
  Button,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { useTrainingRuns } from "src/api/rl-training/trainingRuns";
import { RL_COPY, RL_ROW_COPY } from "./rl.constants";
import { TextLink } from "./RlTrainingGuide";
import useOpenRlSetup from "./useOpenRlSetup";

// The locked-version card's line into RL training.
export default function RlTrainingRow({ envId, disabledReason = null }) {
  const access = useRlAccess(envId);
  const lock = access.data?.locked ? access.data.lock : null;
  // null from an older backend that doesn't say: treated as available.
  const unavailable = access.data?.rlAvailable === false;
  const runs = useTrainingRuns(envId, { enabled: Boolean(lock) });
  const openRlSetup = useOpenRlSetup();
  // Held until the count lands too, so it doesn't pop in after the label.
  const loading = access.isPending || (lock && runs.isPending);
  const count = runs.data?.namedCount;
  // Without a lock the reason is only "lock it", which may not be possible yet; say lock first instead.
  const reason =
    lock && unavailable
      ? access.data.unavailableReason || RL_ROW_COPY.unavailable
      : null;
  // A lock is real even when trainers can't connect, so its label and runs still show.
  const text = lock
    ? [
        RL_ROW_COPY.openOn(lock.label),
        count ? RL_ROW_COPY.runs(count) : null,
        lock.stale ? RL_ROW_COPY.stale : null,
        reason,
      ]
        .filter(Boolean)
        .join(" · ")
    : RL_ROW_COPY.notLocked;

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      data-testid="rl-training-row"
      // minHeight: the row's height with its small button, so it doesn't jump when the button shows.
      sx={{
        borderTop: 1,
        borderColor: "divider",
        px: 1.5,
        py: 1.25,
        minHeight: 49,
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          flexShrink: 0,
        }}
      >
        {RL_COPY.title}
      </Typography>
      {loading ? (
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Skeleton
            variant="rounded"
            width={140}
            height={12}
            sx={{ bgcolor: "divider" }}
          />
        </Box>
      ) : access.isLoadingError ? (
        <Typography sx={{ typography: "s3", color: "text.secondary", flex: 1 }}>
          {RL_ROW_COPY.loadError}{" "}
          <TextLink onClick={() => access.refetch()}>{RL_COPY.retry}</TextLink>
        </Typography>
      ) : (
        <OverflowTooltip title={text}>
          <Typography
            noWrap
            sx={{
              typography: "s3",
              color: lock ? "text.secondary" : "text.tertiary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {text}
          </Typography>
        </OverflowTooltip>
      )}
      {/* rl-access only refuses trainer sessions; the drawer still explains locking and the hosted way. */}
      {!access.isPending && (
        <Tooltip arrow title={disabledReason || ""}>
          <span>
            <Button
              size="small"
              variant="outlined"
              disabled={Boolean(disabledReason)}
              onClick={openRlSetup}
              sx={{
                color: "text.primary",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              {RL_ROW_COPY.open}
            </Button>
          </span>
        </Tooltip>
      )}
    </Stack>
  );
}

RlTrainingRow.propTypes = {
  envId: PropTypes.string.isRequired,
  disabledReason: PropTypes.string,
};
