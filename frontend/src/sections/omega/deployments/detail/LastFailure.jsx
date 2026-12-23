import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import LogViewer from "../components/LogViewer";
import { lastFailureOf, servingRevision } from "../lib/deploymentStatus";
import { relativeTime } from "../lib/format";
import { useLogStream } from "../lib/useLogStream";

function BuildLog({ id, revision }) {
  const stream = useLogStream(id, { source: "build", revision });
  return (
    <LogViewer
      stream={stream}
      height={260}
      testId="failure-build-log"
      source="build"
      emptyText="This revision has no log lines."
    />
  );
}

BuildLog.propTypes = {
  id: PropTypes.string.isRequired,
  revision: PropTypes.number.isRequired,
};

/**
 * Why the last deploy (or rollback, or restart) failed, in the server's own
 * words, what serves meanwhile, and that revision's build log on request.
 * Nothing while the last operation is fine.
 */
export default function LastFailure({ deployment }) {
  const [logOpen, setLogOpen] = useState(false);
  const failure = lastFailureOf(deployment);
  if (!failure) return null;
  const { word, revision, reason, at } = failure;
  const live = servingRevision(deployment);
  const canReadLog = Number.isSafeInteger(revision) && revision >= 1;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Alert
        severity={live === null ? "error" : "warning"}
        data-testid="deployment-last-failure"
        action={
          canReadLog ? (
            <Button
              size="small"
              color="inherit"
              onClick={() => setLogOpen((open) => !open)}
              aria-expanded={logOpen}
              data-testid="failure-log-toggle"
              sx={{ whiteSpace: "nowrap" }}
            >
              {logOpen ? "Hide build log" : "Show build log"}
            </Button>
          ) : null
        }
      >
        <Typography typography="s1" fontWeight="fontWeightMedium">
          {`The last ${word}${canReadLog ? ` (revision ${revision})` : ""} failed${at ? ` ${relativeTime(at)}` : ""}.`}{" "}
          {live === null
            ? "Nothing is serving."
            : `Revision ${live} keeps serving.`}
        </Typography>
        <Typography
          typography="s2"
          sx={{ mt: 0.5, overflowWrap: "anywhere", whiteSpace: "pre-wrap" }}
        >
          {reason || "The server gave no reason."}
        </Typography>
      </Alert>
      {logOpen && canReadLog && (
        <BuildLog id={deployment.id} revision={revision} />
      )}
    </Box>
  );
}

LastFailure.propTypes = { deployment: PropTypes.object.isRequired };
