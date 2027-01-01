import PropTypes from "prop-types";
import { useState } from "react";
import { Alert, Box, Link, Stack, Typography } from "@mui/material";

import { COMPARE_COPY } from "../../workspace.constants";
import { compareRunName } from "./compareCells";
import { versionChanges } from "./version_changes";
import VersionChangesDrawer from "./version_changes_drawer";

const COPY = COMPARE_COPY.versions;

/**
 * Says when a compared run used another environment or scenario version than
 * the baseline, and which, so a score change isn't read as the agent's alone.
 * Nothing when every run used the baseline's versions.
 */
export default function VersionChangesNotice({ envId, runs }) {
  // The run stays picked while the drawer slides out, so it doesn't go blank.
  const [pickedId, setPickedId] = useState(null);
  const [open, setOpen] = useState(false);
  const changed = versionChanges(runs);
  if (!changed.length) return null;
  const environmentChanged = changed.some(({ changes }) =>
    changes.some(({ piece }) => piece === "environment"),
  );
  return (
    <>
      <Alert severity="warning" data-testid="compare-version-changes">
        <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
          {environmentChanged ? COPY.environmentChanged : COPY.scenariosChanged}
        </Typography>
        <Stack component="ul" spacing={0.25} sx={{ m: 0, mt: 0.5, p: 0 }}>
          {changed.map(({ run, changes }) => (
            <Box
              key={run.id}
              component="li"
              sx={{ typography: "s1", listStyle: "none" }}
            >
              {COPY.line(compareRunName(run), changes)}{" "}
              <Link
                component="button"
                type="button"
                color="inherit"
                underline="always"
                aria-label={COPY.viewFor(compareRunName(run))}
                onClick={() => {
                  setPickedId(run.id);
                  setOpen(true);
                }}
                sx={{ typography: "s1", verticalAlign: "baseline" }}
              >
                {COPY.view}
              </Link>
            </Box>
          ))}
        </Stack>
      </Alert>
      <VersionChangesDrawer
        envId={envId}
        open={open}
        changed={changed.find(({ run }) => run.id === pickedId) ?? null}
        onClose={() => setOpen(false)}
      />
    </>
  );
}
VersionChangesNotice.propTypes = {
  envId: PropTypes.string.isRequired,
  runs: PropTypes.arrayOf(PropTypes.object).isRequired,
};
