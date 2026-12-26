import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import { useChangeStory } from "../api/activity";
import DeployIcon from "../components/DeployIcon";
import { StatusChip } from "../components/StatusChip";
import { eventOf, revisionChanges, whoMade } from "../lib/changeStory";
import {
  HOLD_LABELS,
  WAITING_LABEL,
  servingRevision,
} from "../lib/deploymentStatus";
import {
  UNDELETED,
  absoluteTime,
  actionLabel,
  isBusy,
  outcomeLabel,
  relativeTime,
  shortDigest,
} from "../lib/format";
import { holdOf, mayBeGone, startWaitOf } from "../lib/holdState";
import { computeRevisionDiff } from "../lib/revisionDiff";
import { RevisionDiffPanel, RollbackDialog } from "./actions";

const mono = { fontFamily: "monospace", fontSize: 11 };

/**
 * A revision can be served again only if it served before and is not serving
 * now. The server refuses it while the deployment is stopped or paused. After a
 * delete that left the agent down or asleep its image may be gone, so it is not
 * offered.
 */
// eslint-disable-next-line react-refresh/only-export-components
export const canRollBackTo = (deployment, revision) =>
  Boolean(revision.liveAt) &&
  revision.revision !== deployment.liveRevision &&
  deployment.liveRevision !== null &&
  !holdOf(deployment) &&
  !mayBeGone(deployment) &&
  !isBusy(deployment.status);

const OUTCOME_COLORS = { live: "success.main", failed: "error.main" };
const ENDED_EARLY = new Set(["failed", "cancelled"]);
const SERVED = new Set(["live", "superseded"]);

/** Whether no other revision went live after this one did. */
const servedLast = ({ revisions = [] }, { liveAt }) =>
  Boolean(liveAt) &&
  !revisions.some((other) => Date.parse(other.liveAt) > Date.parse(liveAt));

/**
 * "live" only for the revision that serves, whatever its record still says;
 * for the one that serves again later, what keeps it from serving ("stopped",
 * "paused", or on the way there or back; "waiting" while it is down, "not
 * fully deleted" when it may be gone).
 */
function shownStatus(deployment, revision) {
  let hold = holdOf(deployment)?.kind ?? null;
  if (!hold && startWaitOf(deployment)) hold = "waiting";
  else if (!hold && mayBeGone(deployment)) hold = UNDELETED;
  const current = hold ? deployment.liveRevision : servingRevision(deployment);
  if (revision.revision === current)
    return deployment.stopped?.closing === true && hold === "stopped"
      ? "closing"
      : hold ?? "live";
  if (!SERVED.has(revision.status)) return revision.status;
  // The last one that served was not replaced by another when nothing is live,
  // whatever the server calls it: a restart that failed can end it. It is also
  // the one that the server keeps trying to start.
  if (deployment.liveRevision !== null || !servedLast(deployment, revision))
    return "superseded";
  return hold === "waiting" ? hold : "idle";
}

function RevisionRow({
  deployment,
  revision,
  liveRevisionRecord,
  changed,
  diffOpen,
  onToggleDiff,
  onRollback = null,
}) {
  const status = shownStatus(deployment, revision);
  const env = Object.keys(revision.env || {});
  const secrets = revision.secretRefs || [];
  const { bundle } = revision;
  const deployed = relativeTime(revision.createdAt);
  const wentLive = relativeTime(revision.liveAt);
  // A roll back makes an old revision live again: another one came in between.
  const isLiveSince =
    status === "live" &&
    wentLive &&
    (deployment.revisions ?? []).some(
      (other) =>
        other.revision > revision.revision &&
        Date.parse(other.createdAt) < Date.parse(revision.liveAt),
    );
  const canDiff =
    Boolean(liveRevisionRecord) &&
    revision.revision !== liveRevisionRecord.revision;
  const diff =
    canDiff && diffOpen
      ? computeRevisionDiff(liveRevisionRecord, revision)
      : null;

  return (
    <Box
      data-testid="revision-row"
      data-revision={revision.revision}
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        px: 2,
        py: 1.5,
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-of-type": { borderBottom: 0 },
      }}
    >
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            md: "minmax(0, 1.2fr) minmax(0, 2fr) auto",
          },
          alignItems: "center",
          gap: { xs: 1, md: 2 },
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          <Typography typography="s1" fontWeight="fontWeightMedium">
            Revision {revision.revision}
          </Typography>
          <StatusChip
            status={status}
            label={status === "waiting" ? WAITING_LABEL : HOLD_LABELS[status]}
            testId="revision-status"
          />
        </Box>
        <Box sx={{ minWidth: 0 }}>
          <Typography
            typography="s2"
            color="text.secondary"
            noWrap
            title={
              isLiveSince
                ? `Went live ${absoluteTime(revision.liveAt)}, deployed ${absoluteTime(revision.createdAt)}`
                : absoluteTime(revision.createdAt)
            }
          >
            {isLiveSince
              ? `Went live ${wentLive} · deployed ${deployed}`
              : `Deployed ${deployed}`}
            {bundle && (
              <>
                {" · "}
                <Box component="span" sx={mono}>
                  {shortDigest(bundle.sha256)}
                </Box>{" "}
                · {bundle.files} files
              </>
            )}
          </Typography>
          <Typography typography="s2" color="text.secondary" noWrap>
            {env.length
              ? `${env.length} ${env.length === 1 ? "variable" : "variables"}`
              : "No variables"}{" "}
            · {secrets.length ? `secrets ${secrets.join(", ")}` : "no secrets"}
          </Typography>
          {changed && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
              data-testid="revision-changes"
            >
              Changed from revision {changed.from}: {changed.changes.join(", ")}
            </Typography>
          )}
          {revision.message && ENDED_EARLY.has(revision.status) && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {/* Written when it failed: "Revision 1 is still live" in it
                  need not be so any more. */}
              Reason at that time: {revision.message}
            </Typography>
          )}
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            justifySelf: { xs: "start", md: "end" },
          }}
        >
          {canDiff && (
            <Button
              size="small"
              variant="text"
              color="inherit"
              onClick={() => onToggleDiff(revision.revision)}
              aria-expanded={diffOpen}
              data-testid="revision-diff-toggle"
            >
              {diffOpen ? "Hide diff" : "Diff vs live"}
            </Button>
          )}
          {onRollback && canRollBackTo(deployment, revision) && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onRollback(revision)}
              startIcon={<DeployIcon name="rollback" size={15} />}
              data-testid="rollback"
            >
              Roll back
            </Button>
          )}
        </Box>
      </Box>
      {diff && <RevisionDiffPanel diff={diff} />}
    </Box>
  );
}

RevisionRow.propTypes = {
  deployment: PropTypes.object.isRequired,
  revision: PropTypes.object.isRequired,
  liveRevisionRecord: PropTypes.object,
  /** What it changed against the revision before (lib/changeStory.js). */
  changed: PropTypes.object,
  diffOpen: PropTypes.bool.isRequired,
  onToggleDiff: PropTypes.func.isRequired,
  /** Absent for somebody who may not roll back. */
  onRollback: PropTypes.func,
};

/** Who made a change, and why where they said so. */
function ChangeMaker({ entry, story }) {
  const who = whoMade(entry, eventOf(entry, story.events), story);
  if (!who && !entry.reason) return null;
  const verb = entry.outcome === "cancelled" ? "Cancelled by" : "By";
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      sx={{ overflowWrap: "anywhere" }}
      data-testid="history-maker"
    >
      {who && `${verb} ${who}`}
      {who && entry.reason && ". "}
      {entry.reason && `Reason: ${entry.reason}`}
    </Typography>
  );
}

ChangeMaker.propTypes = {
  entry: PropTypes.object.isRequired,
  story: PropTypes.object.isRequired,
};

function History({ history, story }) {
  if (!history.length) return null;
  return (
    <Box>
      <Typography typography="s1" fontWeight="fontWeightMedium" sx={{ mb: 1 }}>
        History
      </Typography>
      <Box
        component="ol"
        data-testid="deployment-history"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {[...history].reverse().map((entry) => (
          <Box
            component="li"
            key={entry.seq}
            data-testid="history-entry"
            data-action={entry.action}
            data-revision={entry.revision}
            sx={{
              display: "flex",
              justifyContent: "space-between",
              gap: 2,
              px: 2,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              "&:last-of-type": { borderBottom: 0 },
            }}
          >
            <Box sx={{ minWidth: 0 }}>
              <Typography typography="s2" color="text.primary">
                {actionLabel(entry.action)}: revision {entry.revision}
                {entry.previousRevision &&
                entry.previousRevision !== entry.revision
                  ? ` (from ${entry.previousRevision})`
                  : ""}{" "}
                <Box
                  component="span"
                  data-testid="history-outcome"
                  sx={{
                    color:
                      OUTCOME_COLORS[outcomeLabel(entry)] || "text.secondary",
                  }}
                >
                  {outcomeLabel(entry)}
                </Box>
              </Typography>
              <ChangeMaker entry={entry} story={story} />
            </Box>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ flexShrink: 0 }}
              title={entry.at}
            >
              {absoluteTime(entry.at)}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

History.propTypes = {
  history: PropTypes.array.isRequired,
  story: PropTypes.object.isRequired,
};

export default function RevisionsTab({ deployment }) {
  const canManage = useCanManageDeployments();
  const [target, setTarget] = useState(null);
  const [expandedDiff, setExpandedDiff] = useState(null);
  const story = useChangeStory(deployment);
  const revisions = deployment.revisions || [];
  const liveRevisionRecord =
    revisions.find((r) => r.revision === deployment.liveRevision) || null;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
      <Box
        data-testid="revisions-list"
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
        }}
      >
        {revisions.map((revision) => (
          <RevisionRow
            key={revision.revision}
            deployment={deployment}
            revision={revision}
            liveRevisionRecord={liveRevisionRecord}
            changed={revisionChanges(deployment, revision, story.events)}
            diffOpen={expandedDiff === revision.revision}
            onToggleDiff={(rev) =>
              setExpandedDiff((prev) => (prev === rev ? null : rev))
            }
            onRollback={canManage ? setTarget : null}
          />
        ))}
      </Box>
      <History history={deployment.history || []} story={story} />
      {target && (
        <RollbackDialog
          deployment={deployment}
          target={target}
          liveRevisionRecord={liveRevisionRecord}
          onClose={() => setTarget(null)}
        />
      )}
    </Box>
  );
}

RevisionsTab.propTypes = { deployment: PropTypes.object.isRequired };
