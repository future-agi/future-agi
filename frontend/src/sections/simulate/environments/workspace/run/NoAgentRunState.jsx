import PropTypes from "prop-types";
import { Box, Button } from "@mui/material";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import EmptyState from "../../components/EmptyState";
import { LIVE_RUN_PLAN_COPY as COPY } from "./liveRunPlan.constants";

export default function NoAgentRunState({ envId }) {
  const overviewPath = `${paths.dashboard.simulate.environments.detail(envId)}?tab=overview`;

  return (
    <Box
      data-testid="run-no-agent-state"
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        justifyContent: "center",
        p: 2,
      }}
    >
      <EmptyState
        icon="solar:link-circle-linear"
        title={COPY.noAgentTitle}
        body={COPY.noAgentBody}
        action={
          <Button
            component={RouterLink}
            to={overviewPath}
            variant="contained"
            color="primary"
            size="small"
          >
            {COPY.openOverview}
          </Button>
        }
      />
    </Box>
  );
}

NoAgentRunState.propTypes = {
  envId: PropTypes.string.isRequired,
};
