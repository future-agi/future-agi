import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Alert, Box, Link, Stack, Typography } from "@mui/material";

import { paths } from "src/routes/paths";
import { COMPARE_COPY } from "../../workspace.constants";
import { compareRunName } from "./compareCells";
import { versionChanges } from "./versionChanges";

const COPY = COMPARE_COPY.versions;

/**
 * Says when the compared runs used different versions, and for each run
 * whether only its scenarios were edited or its environment changed too.
 * Nothing when every run used the baseline's versions.
 */
export default function VersionChangesNotice({ envId, runs }) {
  const changes = versionChanges(runs);
  if (!changes.length) return null;
  // The run's version, compared there with the baseline's.
  const historyOf = ({ environment, scenarios }) => {
    const change = environment || scenarios;
    const version = `${environment ? "environment" : "suite"}:${change.toId}`;
    return `${paths.dashboard.simulate.environments.workspaceTab(
      envId,
      "versions",
    )}&version=${version}&against=${change.fromId}`;
  };
  return (
    <Alert severity="warning" data-testid="compare-version-changes">
      <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
        {changes.some((one) => one.environment)
          ? COPY.environmentChanged
          : COPY.scenariosOnly}
      </Typography>
      <Stack component="ul" spacing={0.25} sx={{ m: 0, mt: 0.5, p: 0 }}>
        {changes.map((one) => (
          <Box
            key={one.run.id}
            component="li"
            sx={{ typography: "s1", listStyle: "none" }}
          >
            {COPY.line(compareRunName(one.run), one)}{" "}
            <Link
              component={RouterLink}
              to={historyOf(one)}
              color="inherit"
              underline="always"
              aria-label={COPY.viewFor(compareRunName(one.run))}
            >
              {COPY.view}
            </Link>
          </Box>
        ))}
      </Stack>
    </Alert>
  );
}
VersionChangesNotice.propTypes = {
  envId: PropTypes.string.isRequired,
  runs: PropTypes.arrayOf(PropTypes.object).isRequired,
};
