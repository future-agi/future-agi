import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Link, Tooltip } from "@mui/material";
import { enqueueSnackbar } from "src/components/snackbar";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import { askExplanationRequest, startExplanation } from "./whyApi";

// A "Why?" text link on the Ask page for an answer whose share stepped: it
// starts an explanation of that answer's share, or joins the same one still
// running, and opens it in the explainer. Shown only with the explainer on,
// a run to explain, a role that can start one, and the Insights licence.

const askWhyPropTypes = {
  projectId: PropTypes.string,
  taskId: PropTypes.string,
  configId: PropTypes.string,
  /** The answer whose share stepped. */
  answer: PropTypes.string,
  /** The run's window, in ms. */
  from: PropTypes.number,
  to: PropTypes.number,
  /** When the share stepped, in ms. */
  at: PropTypes.number,
  /** The link's words. */
  label: PropTypes.string.isRequired,
  tooltip: PropTypes.string,
};

function ShownAskWhyLink({
  projectId,
  taskId,
  configId,
  answer,
  from,
  to,
  at,
  label,
  tooltip,
}) {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  // False once the user has moved on from this page.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const open = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const opened = await startExplanation(
        askExplanationRequest({
          projectId,
          taskId,
          configId,
          answer,
          from,
          to,
          at,
        }),
      );
      if (opened?.id && mountedRef.current) {
        navigate(paths.dashboard.insightsHub.why(projectId, opened.id), {
          state: { from: "ask" },
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't explain this change." }),
        { variant: "error" },
      );
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <Tooltip title={tooltip || ""} describeChild>
      <Link
        component="button"
        type="button"
        variant="s1"
        underline="hover"
        aria-disabled={busy || undefined}
        aria-busy={busy || undefined}
        onClick={open}
        sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
      >
        {label}
      </Link>
    </Tooltip>
  );
}

ShownAskWhyLink.propTypes = askWhyPropTypes;

// The Insights licence is read only once the link could show, so Ask with
// the explainer off reads nothing more. Hidden while it loads and when it
// is denied, as the other Ask entries to the explainer are.
function LicensedAskWhyLink(props) {
  const { allowed } = useFeatureAllowed(CAPABILITY.INSIGHTS);
  return allowed ? <ShownAskWhyLink {...props} /> : null;
}

LicensedAskWhyLink.propTypes = askWhyPropTypes;

export default function AskWhyLink(props) {
  const { enabled } = useWhyExplainerFlag();
  // Starting an explanation is a write a Viewer can't make.
  const canRun = useCanStartRuns();
  const { projectId, taskId, configId, answer, from, to } = props;
  if (
    !enabled ||
    !canRun ||
    !projectId ||
    !taskId ||
    !configId ||
    !answer ||
    !Number.isFinite(from) ||
    !Number.isFinite(to)
  ) {
    return null;
  }
  return <LicensedAskWhyLink {...props} />;
}

AskWhyLink.propTypes = askWhyPropTypes;
