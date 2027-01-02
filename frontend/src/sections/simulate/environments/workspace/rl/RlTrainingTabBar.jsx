import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { TextLink } from "./RlTrainingGuide";
import {
  RL_COMPARE_PARAM,
  RL_HELP_COPY,
  RL_HELP_PARAM,
  RL_RUNS_COPY,
  RL_RUN_PARAM,
} from "./rl.constants";

// Beside the Runs views while Training runs is open: what the held-out score measures,
// and How grading works (?rlHelp=grading, which the view's drawer reads).
export default function RlTrainingTabBar({ envId }) {
  const access = useRlAccess(envId);
  const [params, setParams] = useSearchParams();
  const lock = access.data?.locked ? access.data.lock : null;
  const listing = !params.has(RL_RUN_PARAM) && !params.has(RL_COMPARE_PARAM);
  const line = [
    lock && listing && RL_RUNS_COPY.runsOn(lock.label),
    RL_RUNS_COPY.tabBar(lock?.testTasks),
  ]
    .filter(Boolean)
    .join(" · ");
  const openGrading = () =>
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.set(RL_HELP_PARAM, "grading");
        return next;
      },
      { replace: true },
    );
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ flex: "1 1 0", minWidth: "min(360px, 100%)" }}
    >
      {access.isLoading ? (
        <Box
          sx={{
            height: 28,
            minWidth: 0,
            display: "flex",
            alignItems: "center",
          }}
        >
          <Skeleton variant="text" width={340} sx={{ bgcolor: "divider" }} />
        </Box>
      ) : (
        <Typography
          sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
        >
          {line}
        </Typography>
      )}
      <TextLink onClick={openGrading}>{RL_HELP_COPY.grading.link}</TextLink>
    </Stack>
  );
}

RlTrainingTabBar.propTypes = {
  envId: PropTypes.string.isRequired,
};
