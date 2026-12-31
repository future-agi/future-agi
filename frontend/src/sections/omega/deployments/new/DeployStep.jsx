import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";

import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";

import { useCanManageDeployments } from "../../code/manageRole";
import { observeSettingOf } from "../api/deploymentsApi";
import { useDeployment } from "../api/queries";
import AccessTokenNotice from "../components/AccessTokenNotice";
import CallExample from "../components/CallExample";
import CopyField from "../components/CopyField";
import DeployIcon from "../components/DeployIcon";
import { errorCopy, ownWords } from "../components/DeploymentErrorState";
import LogViewer from "../components/LogViewer";
import OpenInStudio from "../components/OpenInStudio";
import { isHostOnly } from "../lib/reach";
import { formatBytes, PROJECT_MANIFEST } from "../lib/bundle";
import { TRACE_ENV_NAMES } from "../lib/envNames";
import { envTooLargeCopy } from "../lib/envSize";
import { isBusy, shortDigest } from "../lib/format";
import { startWaitWords } from "../lib/holdState";
import { deploymentPath } from "../lib/links";
import { traceRuleOf } from "../lib/observeState";
import { redeployChanges } from "../lib/redeploy";
import { replicaFilesNote } from "../lib/replicaFiles";
import { normalizeScaling, tracesProjectOf } from "../lib/scalingTracing";
import { useLogStream } from "../lib/useLogStream";
import DeployProgress from "./DeployProgress";
import { ReviewChange, ReviewNames } from "./ReviewChanges";

function Row({ label, children }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", sm: "160px 1fr" },
        gap: { xs: 0.25, sm: 2 },
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-of-type": { borderBottom: 0 },
      }}
    >
      <Typography typography="s2" color="text.secondary">
        {label}
      </Typography>
      <Box sx={{ minWidth: 0, typography: "s1", overflowWrap: "anywhere" }}>
        {children}
      </Box>
    </Box>
  );
}

Row.propTypes = { label: PropTypes.node, children: PropTypes.node };

const mono = { fontFamily: "monospace", fontSize: 12 };

/** A setting the engine did not report and nobody changed: no guess is shown. */
const unreported = (change) =>
  Boolean(change) && !change.known && !change.changed;

const replicaRange = ({ minReplicas: min, maxReplicas: max }) =>
  min === max ? `${min}` : `${min}–${max}`;

const contentWords = ({ captureContent }) =>
  captureContent ? "with inputs and outputs" : "without inputs and outputs";

/** What will be sent, before it is sent. */
export function DeployReview({
  bundle,
  settings,
  checks,
  replicaFiles,
  tracesSent,
  studioPage,
}) {
  const changes = redeployChanges(settings, checks);
  const before = changes?.scaling.before;
  const scaling = normalizeScaling(settings.scaling);
  const filesNote = replicaFilesNote(scaling.maxReplicas, replicaFiles);
  const tracing = observeSettingOf(settings.tracing);
  const tracedBefore = changes?.tracing.known ? changes.tracing.before : null;
  const project =
    settings.base?.observe?.projectName || tracesProjectOf(settings.name);
  return (
    <Box
      data-testid="deploy-review"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        px: 2,
      }}
    >
      <Row label="Name">
        <Box component="span" sx={mono}>
          {settings.name}
        </Box>
        {changes && (
          <Typography component="span" typography="s2" color="text.secondary">
            {" · a new version of this deployment"}
          </Typography>
        )}
      </Row>
      <Row label="Project">
        {bundle.manifest.name || bundle.manifest.file || PROJECT_MANIFEST} ·{" "}
        {bundle.files.length} files · {formatBytes(bundle.size)} ·{" "}
        <Box component="span" sx={mono}>
          {shortDigest(bundle.sha256)}
        </Box>
      </Row>
      <Row label="Variables">
        <ReviewNames
          names={Object.keys(checks.env)}
          changes={changes?.variables}
          // An older engine shows no value to compare with: typed is typed.
          words={changes?.keepsEnv ? undefined : { changed: "Typed again" }}
        />
      </Row>
      <Row label="Secrets">
        <ReviewNames names={settings.secretRefs} changes={changes?.secrets} />
      </Row>
      <Row label="Scaling">
        {!settings.scaling ? (
          "One replica that stays on"
        ) : unreported(changes?.scaling) ? (
          "Stays as it is"
        ) : (
          <>
            <Box component="span" sx={{ fontVariantNumeric: "tabular-nums" }}>
              {replicaRange(scaling)}{" "}
              {scaling.maxReplicas === 1 ? "replica" : "replicas"} ·{" "}
              {scaling.minReplicas === 0 ? "scales to zero" : "always on"}
            </Box>
            <ReviewChange
              change={changes?.scaling}
              before={changes?.scaling.known ? replicaRange(before) : undefined}
            />
            {filesNote && (
              <Typography
                typography="s2"
                color="text.secondary"
                data-testid="review-own-disk-note"
              >
                {filesNote}
              </Typography>
            )}
          </>
        )}
      </Row>
      <Row label="Observe tracing">
        {unreported(changes?.tracing) ? (
          "Stays as it is"
        ) : tracing.enabled && tracesSent === false ? (
          "On, but this server does not send deployment traces to Observe"
        ) : tracing.enabled ? (
          <>
            {"On → "}
            <Box component="span" sx={mono}>
              {project}
            </Box>
            {traceRuleOf(settings.base)?.noContent
              ? " · without inputs and outputs, which this server keeps out"
              : ` · ${contentWords(tracing)}`}
          </>
        ) : (
          "Off"
        )}
        {!unreported(changes?.tracing) && (
          <ReviewChange
            change={changes?.tracing}
            before={
              tracedBefore &&
              (tracedBefore.enabled
                ? `on ${contentWords(tracedBefore)}`
                : "off")
            }
          />
        )}
      </Row>
      {(studioPage !== false || settings.studio || changes?.studio.changed) && (
        <Row label="Studio page">
          {!settings.studio
            ? "Off"
            : studioPage === false
              ? "Served, but nobody can open it at a public address"
              : "Served"}
          <ReviewChange change={changes?.studio} />
        </Row>
      )}
    </Box>
  );
}

DeployReview.propTypes = {
  bundle: PropTypes.object.isRequired,
  settings: PropTypes.object.isRequired,
  checks: PropTypes.object.isRequired,
  /** What the server says about files (lib/replicaFiles.js). */
  replicaFiles: PropTypes.object,
  /** Whether traces can reach Observe (lib/observeState.js). */
  tracesSent: PropTypes.bool,
  /** False where nobody can open the Studio page of a deployment. */
  studioPage: PropTypes.bool,
};

/** The revision this wizard started, as EE reports it now. */
function trackedStatus(detail, revision) {
  if (!detail) return { status: "queued", message: null };
  if (
    detail.operation?.revision === revision &&
    detail.operation.action === "deploy"
  ) {
    return {
      status: detail.operation.status,
      message: detail.operation.message,
    };
  }
  const record = (detail.revisions || []).find((r) => r.revision === revision);
  if (!record) return { status: detail.status, message: detail.message };
  return {
    status: record.status === "superseded" ? "live" : record.status,
    message: record.message,
  };
}

/** After the deploy: the server, or somebody, starts the revision afresh. */
const isRestarting = ({ status, operation }) =>
  isBusy(status) && ["restart", "token_rotation"].includes(operation?.action);

/** What became of the deploy, in one line. */
function trackerTitle({ detail, revision, live, failed, waits, restarts }) {
  if (waits) return `${detail.name} is down`;
  if (restarts) return `${detail.name} is restarting`;
  if (live)
    return isHostOnly(detail)
      ? `${detail?.name} is running on this host`
      : `${detail?.name} is live`;
  return failed
    ? `Revision ${revision} did not go live`
    : `Deploying ${detail?.name ?? ""} · revision ${revision}`;
}

/** Live progress of one accepted deploy: status line, build log, then the result. */
export function DeployTracker({ id, revision, onEdit }) {
  const navigate = useNavigate();
  const query = useDeployment(id);
  const detail = query.data;
  const { status, message } = trackedStatus(detail, revision);
  const log = useLogStream(id, { source: "build", revision });
  const live = status === "live";
  const failed = status === "failed";
  // It went live and is down since: the server starts it again by itself.
  const waits = live ? startWaitWords(detail) : null;
  const restarts = live && isRestarting(detail);

  return (
    <Box
      data-testid="deploy-tracker"
      data-status={status}
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "baseline",
          gap: 1,
          flexWrap: "wrap",
        }}
      >
        <Typography typography="m3" fontWeight="fontWeightMedium" role="status">
          {trackerTitle({ detail, revision, live, failed, waits, restarts })}
        </Typography>
      </Box>
      {waits && (
        <Alert severity="warning" variant="outlined" data-testid="deploy-waits">
          {waits}
        </Alert>
      )}
      {restarts && (
        <Alert severity="info" variant="outlined" data-testid="deploy-restarts">
          Calls may get no answer until it has started again.
        </Alert>
      )}
      {!waits && !restarts && (
        <DeployProgress
          status={status}
          message={isBusy(status) || failed ? message : null}
          hostOnly={isHostOnly(detail)}
        />
      )}
      {/* The only copy: shown from the first moment, not once the build ends. */}
      <AccessTokenNotice id={id} />
      {live && detail?.url && (
        <Box
          data-testid="deploy-result"
          sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
        >
          <CopyField
            value={detail.url}
            label="deployment URL"
            testId="deploy-url"
          />
          <CallExample deployment={detail} />
          <Box
            sx={{
              display: "flex",
              gap: 1.5,
              flexWrap: "wrap",
              alignItems: "flex-start",
            }}
          >
            <Button
              variant="contained"
              color="primary"
              size="small"
              onClick={() => navigate(deploymentPath(id))}
              data-testid="view-deployment"
            >
              View deployment
            </Button>
            {/* The access token is shown just above (AccessTokenNotice). */}
            <OpenInStudio deployment={detail} withHint={false} tokenOnScreen />
          </Box>
        </Box>
      )}
      {failed && (
        <Box sx={{ display: "flex", gap: 1 }}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={onEdit}
          >
            Back to settings
          </Button>
          <Button
            size="small"
            color="inherit"
            onClick={() => navigate(deploymentPath(id, "logs"))}
          >
            Open logs
          </Button>
        </Box>
      )}
      <Box>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          sx={{ mb: 1 }}
        >
          Build log
        </Typography>
        <Typography typography="s2" color="text.secondary" sx={{ mb: 1 }}>
          Build setup details are hidden so the useful steps stay easy to scan.
        </Typography>
        <LogViewer
          stream={log}
          height={{ xs: 260, sm: 320 }}
          source="build"
          testId="build-log"
        />
      </Box>
    </Box>
  );
}

DeployTracker.propTypes = {
  id: PropTypes.string.isRequired,
  revision: PropTypes.number.isRequired,
  onEdit: PropTypes.func.isRequired,
};

/** A variable to keep that the running version does not have any more. */
const goneCopy = (error) => {
  const names = error.detail?.names;
  return error.code === "env_changed" && Array.isArray(names)
    ? `The variables of this deployment changed meanwhile: ${names.join(", ")} can't be kept any more. Open this page again to see what it runs with now, then deploy.`
    : null;
};

/** The likely reason when names are sent that some servers set themselves. */
const traceNamesCopy = (error, names) => {
  const taken = names.filter((name) => TRACE_ENV_NAMES.includes(name));
  return error.code === "validation" && taken.length > 0
    ? `This server probably sends traces to Observe itself and sets ${taken.join(", ")} for that, so a deployment can't. Remove ${taken.length === 1 ? "it" : "them"} and deploy again.`
    : null;
};

/**
 * For an answer that turns the request down without words a page may show:
 * sending the same request again changes nothing, so it doesn't say "Try again".
 */
const unexplained = (error) =>
  [400, 409, 413, 422].includes(error.status)
    ? `The server refused this deployment and gave no reason that can be shown here (${error.code || error.status}). Sending it again won't change that. Check the settings, or contact Future AGI support with this code.`
    : null;

/** Why the deploy was not accepted. `names`: the variables and secrets it sent. */
export function CreateError({ error, resent = false, names = [] }) {
  const canManage = useCanManageDeployments();
  const note = useReauthNote(error, "Press Deploy to send it.");
  if (!error) return null;
  const copy = errorCopy(error, { canManage });
  // These words already say what failed; the general heading is only for a
  // failure that came without them.
  const reason = copy.fallback
    ? envTooLargeCopy(error, names) ||
      goneCopy(error) ||
      ownWords(error) ||
      traceNamesCopy(error, names) ||
      unexplained(error)
    : note?.text;
  const mayHaveStarted =
    error.signInExpired || (resent && isReauthNeeded(error));
  return (
    <Alert
      severity="error"
      variant="outlined"
      data-testid="deploy-error"
      action={
        error.signInExpired ? (
          <Button
            size="small"
            color="inherit"
            onClick={() => window.location.reload()}
          >
            {copy.reloadLabel || "Reload page"}
          </Button>
        ) : (
          note?.action
        )
      }
    >
      {!reason && <strong>{copy.title}. </strong>}
      {reason || copy.description || error.message}
      {mayHaveStarted && (
        <Box component="span" sx={{ display: "block", mt: 0.5 }}>
          The deployment may have started all the same: look in the list first.
        </Box>
      )}
      {copy.hint && (
        <Box component="span" sx={{ display: "block", mt: 0.5 }}>
          {copy.hint}
        </Box>
      )}
    </Alert>
  );
}

CreateError.propTypes = {
  error: PropTypes.object,
  /** This request was sent before, and no clear answer came. */
  resent: PropTypes.bool,
  names: PropTypes.arrayOf(PropTypes.string),
};

export function DeployButton({ onClick, pending, disabled }) {
  return (
    <Button
      variant="contained"
      color="primary"
      onClick={onClick}
      disabled={disabled || pending}
      startIcon={<DeployIcon name="rocket" size={16} />}
      data-testid="deploy-submit"
    >
      {pending ? "Sending…" : "Deploy"}
    </Button>
  );
}

DeployButton.propTypes = {
  onClick: PropTypes.func.isRequired,
  pending: PropTypes.bool,
  disabled: PropTypes.bool,
};
