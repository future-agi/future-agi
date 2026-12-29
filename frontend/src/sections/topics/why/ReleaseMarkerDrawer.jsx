import React, { useEffect, useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  IconButton,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import CodeBlock from "src/components/code-block";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { publicApiOrigin } from "src/sections/skills/utils/origin";
import {
  COMMIT_TIME_POWERSHELL,
  COMMIT_TIME_SHELL,
  LANES,
  LANE_ICON,
  LANE_LABEL,
  LANE_WORD,
  deleteMarker,
  formatWhen,
  httpLink,
  laneLabelFor,
  markerAddedMessage,
  markerLaneLabel,
  markerPowerShellSnippet,
  markerShellSnippet,
  recordMarker,
  useRecordedChanges,
  whyKeys,
} from "./whyApi";

// "Mark a change": a deploy, flag or outage the lanes can't see, added by
// hand with its name, time and the lane it belongs in, and, under "Send
// from CI", how to record each release of the agent from CI with one HTTP
// call, so it shows in the Agent lane. The snippets name the key variables
// and never show a key. Anyone can copy them; only editors can use the
// form. A change added here shows on the project's charts at once, and the
// saved explanations whose days hold it read their lanes again.

const DRAWER_TITLE = "Mark a change";

const NAME_MAX = 128;

// The Agent lane's changes are recorded as releases.
const AGENT = "agent";
const RELEASE = "release";

// The kind a change in `lane` is recorded as.
const kindOf = (lane) => (lane === AGENT ? RELEASE : lane);

// The values a change in each lane keeps, `[key, label, placeholder]`: a
// release the versions on either side of it, and the two lanes whose
// marker is the only record of what changed there what the change's row
// shows (the server reads them as its detail): a gateway's rule and the
// share of runs it routes, a knowledge base's document and how often
// replies found it before and after.
const LANE_FIELDS = {
  [AGENT]: [
    ["previous", "Previous version (optional)", ""],
    ["current", "New version (optional)", ""],
  ],
  gateway: [
    ["rule", "Rule (optional)", "e.g. Runs over 8k tokens → larger model"],
    ["routed_share", "Routes (optional)", "e.g. 46%"],
  ],
  kb: [
    ["doc", "Document (optional)", "e.g. refund-policy.md"],
    ["found_before", "Found before (optional)", "e.g. 62%"],
    ["found_after", "Found after (optional)", "e.g. 18%"],
  ],
};
// A rule or a document runs longer than a version.
const FIELD_MAX = { rule: 300, doc: 300 };

// A change type in the picker: its lane's icon, then its name.
function KindOption({ icon, title }) {
  return (
    <Stack direction="row" alignItems="center" gap={1}>
      <Iconify
        icon={icon}
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      {title}
    </Stack>
  );
}

KindOption.propTypes = {
  icon: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
};

// Times the CI keeps across re-runs, named per CI system.
const PIPELINE_TIMES = [
  [
    "GitHub Actions",
    "the workflow run's created-at time, which a re-run keeps",
  ],
  ["GitLab CI", "CI_PIPELINE_CREATED_AT"],
  ["CircleCI", "the pipeline's created-at time"],
  [
    "Jenkins",
    "the build's start time (currentBuild.startTimeInMillis in a Pipeline, in milliseconds: convert it to ISO-8601 UTC). A replay or a restart from a stage is a new build with a new start time, so pass it the first build's AT, for example as a build parameter",
  ],
];

const VIEWER_REASON =
  "Viewers can copy the CI call but can't add a release here.";

const pad = (n) => String(n).padStart(2, "0");

// A datetime-local value, in the browser's time zone.
function localInputValue(date) {
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-` +
    `${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
  );
}

// The form's local time as ISO-8601 UTC, or null when it does not parse.
function isoOf(value) {
  const t = Date.parse(value ?? "");
  return Number.isFinite(t) ? new Date(t).toISOString() : null;
}

function Heading({ children }) {
  return (
    <Typography variant="m3" component="h3">
      {children}
    </Typography>
  );
}

Heading.propTypes = { children: PropTypes.node };

function Body({ children }) {
  return (
    <Typography variant="s1" sx={{ color: "text.secondary" }}>
      {children}
    </Typography>
  );
}

Body.propTypes = { children: PropTypes.node };

// The form's three fields, as the design has them: a name, a time and the
// lane the change belongs in. Only the Agent lane takes the versions on
// either side of the release. `children` sit under the fields (the CI call
// and the changes added so far); Cancel and Add change are the footer.
function MarkForm({
  projectId,
  projectName,
  canEdit,
  voice,
  initialLane,
  titleId,
  onClose,
  children,
}) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [lane, setLane] = useState(
    LANES.includes(initialLane) ? initialLane : AGENT,
  );
  const [details, setDetails] = useState({});
  const [when, setWhen] = useState(() => localInputValue(new Date()));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const fields = LANE_FIELDS[lane] ?? [];
  const trimmed = name.trim();
  const at = isoOf(when);
  const ready =
    canEdit && !busy && Boolean(projectId) && Boolean(trimmed) && Boolean(at);
  const detailField = ([key, label, placeholder]) => (
    <TextField
      key={key}
      label={label}
      placeholder={placeholder || undefined}
      size="small"
      fullWidth
      disabled={!canEdit || busy}
      value={details[key] || ""}
      onChange={(event) =>
        setDetails({ ...details, [key]: event.target.value })
      }
      inputProps={{ maxLength: FIELD_MAX[key] ?? 120 }}
    />
  );

  const submit = async (event) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError("");
    try {
      // Only the values the chosen lane keeps, each filled one.
      const metadata = Object.fromEntries(
        fields
          .map(([key]) => [key, (details[key] || "").trim()])
          .filter(([, value]) => value),
      );
      const kind = kindOf(lane);
      const marker = await recordMarker({
        projectId,
        name: trimmed,
        at,
        ...(kind === RELEASE ? {} : { kind }),
        ...(Object.keys(metadata).length ? { metadata } : {}),
      });
      const added = marker?.name || trimmed;
      enqueueSnackbar(markerAddedMessage(added, kind, voice), {
        variant: "success",
      });
      setName("");
      setDetails({});
      queryClient.invalidateQueries({ queryKey: ["why", "explanation"] });
      // Every list of the project's releases reads again, so the charts on
      // the page draw the new one.
      queryClient.invalidateQueries({
        queryKey: whyKeys.projectMarkers(projectId),
      });
      onClose?.();
    } catch (err) {
      setError(
        actionErrorMessage(err, { fallback: "Couldn't add this change." }),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <Stack
      component="form"
      onSubmit={submit}
      aria-label="Add a change by hand"
      sx={{ minHeight: 0, height: "100%" }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        gap={1}
        sx={{ px: 3, pt: 3, pb: 2 }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography id={titleId} variant="m1" component="h2">
            {DRAWER_TITLE}
          </Typography>
          {projectName && (
            <Typography
              variant="s1"
              data-testid="why-marker-project"
              sx={{ color: "text.secondary", overflowWrap: "anywhere" }}
            >
              {projectName}
            </Typography>
          )}
        </Box>
        <IconButton aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" />
        </IconButton>
      </Stack>
      <Stack
        gap={2}
        sx={{ px: 3, pb: 2, flex: 1, minHeight: 0, overflowY: "auto" }}
      >
        {!canEdit && (
          <Typography
            variant="s3"
            sx={{ color: "text.secondary" }}
            data-testid="why-marker-viewer-reason"
          >
            {VIEWER_REASON}
          </Typography>
        )}
        <TextField
          size="small"
          label="Name"
          placeholder="e.g. Agent 1.9"
          value={name}
          onChange={(event) => setName(event.target.value)}
          disabled={!canEdit}
          inputProps={{ maxLength: NAME_MAX }}
        />
        <TextField
          size="small"
          type="datetime-local"
          label="Time"
          helperText="In your time zone"
          value={when}
          onChange={(event) => setWhen(event.target.value)}
          disabled={!canEdit}
          InputLabelProps={{ shrink: true }}
        />
        <TextField
          select
          size="small"
          label="Type"
          value={lane}
          disabled={!canEdit || busy}
          onChange={(event) => setLane(event.target.value)}
        >
          {/* One type per lane, by the name and icon the strip gives it. */}
          {LANES.map((key) => (
            <MenuItem key={key} value={key}>
              <KindOption
                icon={LANE_ICON[key]}
                title={laneLabelFor(key, voice)}
              />
            </MenuItem>
          ))}
        </TextField>
        {fields.length > 0 && (
          <Stack
            direction={{ xs: "column", sm: lane === AGENT ? "row" : "column" }}
            gap={1}
          >
            {fields.map(detailField)}
          </Stack>
        )}
        {error && (
          <Typography
            variant="s3"
            role="alert"
            sx={{ color: "status.danger.fg" }}
          >
            {error}
          </Typography>
        )}
        {children}
      </Stack>
      <Stack
        direction="row"
        justifyContent="flex-end"
        gap={1}
        sx={{
          px: 3,
          py: 2,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Button color="inherit" onClick={onClose}>
          Cancel
        </Button>
        <Button
          type="submit"
          variant="contained"
          color="primary"
          disabled={!ready}
        >
          Add change
        </Button>
      </Stack>
    </Stack>
  );
}

MarkForm.propTypes = {
  projectId: PropTypes.string,
  projectName: PropTypes.string,
  canEdit: PropTypes.bool.isRequired,
  voice: PropTypes.bool,
  initialLane: PropTypes.string,
  titleId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
  children: PropTypes.node,
};

export default function ReleaseMarkerDrawer({
  open,
  onClose,
  projectId,
  workspaceId,
  showCi = false,
  projectName,
  voice = false,
  lane = AGENT,
}) {
  const titleId = useId();
  const ciId = useId();
  const canEdit = useCanStartRuns();
  // The CI call opens on demand; opened from the Agent lane's Connect, it
  // is what the drawer was opened for, so it starts open.
  const [ciOpen, setCiOpen] = useState(showCi);
  useEffect(() => {
    if (open && showCi) setCiOpen(true);
  }, [open, showCi]);
  const snippets = useMemo(() => {
    const baseUrl = publicApiOrigin().origin;
    const id = projectId ?? "";
    const args = { baseUrl, projectId: id, workspaceId };
    return {
      shell: markerShellSnippet(args),
      powershell: markerPowerShellSnippet(args),
    };
  }, [projectId, workspaceId]);

  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      size="sm"
      PaperProps={{ "aria-labelledby": titleId }}
    >
      <Box
        sx={{ minHeight: 0, height: "100%" }}
        data-testid="why-marker-drawer"
      >
        {/* One form per project: another project starts with an empty one. */}
        <MarkForm
          key={`${projectId ?? ""}:${lane}`}
          projectId={projectId}
          projectName={projectName}
          canEdit={canEdit}
          voice={voice}
          initialLane={lane}
          titleId={titleId}
          onClose={onClose}
        >
          <Box>
            <Button
              variant="text"
              size="small"
              aria-expanded={ciOpen}
              aria-controls={ciId}
              onClick={() => setCiOpen((value) => !value)}
              endIcon={
                <Iconify
                  icon={
                    ciOpen
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={13}
                />
              }
            >
              {ciOpen ? "Hide command" : "Send from CI"}
            </Button>
          </Box>
          {ciOpen && <CiSection id={ciId} snippets={snippets} />}
          {open && (
            <RecordedChanges
              projectId={projectId}
              canEdit={canEdit}
              voice={voice}
            />
          )}
        </MarkForm>
      </Box>
    </SideDrawer>
  );
}

// The changes recorded for the project, newest first: each with its lane
// and day, its link when it carries an http(s) one, and for editors a way
// to remove it (after a confirmation). Nothing while none are recorded.
function RecordedChanges({ projectId, canEdit, voice = false }) {
  const queryClient = useQueryClient();
  const query = useRecordedChanges(projectId);
  const [removing, setRemoving] = useState(null);
  const [busy, setBusy] = useState(false);
  const markers = Array.isArray(query.data) ? query.data : [];
  if (query.isError) {
    return (
      <Typography variant="s3" sx={{ color: "text.secondary" }}>
        Couldn&apos;t load the changes added so far.
      </Typography>
    );
  }
  if (!markers.length) return null;
  const remove = async () => {
    if (!removing || busy) return;
    setBusy(true);
    try {
      await deleteMarker(removing.id);
      enqueueSnackbar(`Removed "${removing.name}".`, { variant: "success" });
      queryClient.invalidateQueries({
        queryKey: whyKeys.projectMarkers(projectId),
      });
      queryClient.invalidateQueries({ queryKey: ["why", "explanation"] });
      setRemoving(null);
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't remove this change." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <Stack gap={1} data-testid="why-recorded-changes">
      <Heading>Changes added</Heading>
      <Box component="ul" sx={{ m: 0, p: 0 }}>
        {markers.map((marker) => {
          const link = httpLink(marker.metadata?.url);
          return (
            <Stack
              key={marker.id}
              component="li"
              direction="row"
              alignItems="center"
              gap={1}
              data-testid="why-recorded-change"
              sx={{ listStyle: "none", minHeight: 32 }}
            >
              <Typography variant="s1" noWrap sx={{ minWidth: 0 }}>
                {marker.name}
              </Typography>
              <Typography
                variant="s3"
                noWrap
                sx={{ color: "text.tertiary", flexShrink: 0 }}
              >
                {[markerLaneLabel(marker, voice), formatWhen(marker.at)]
                  .filter(Boolean)
                  .join(" · ")}
              </Typography>
              <Box sx={{ flex: 1 }} />
              {link && (
                <Link
                  href={link}
                  target="_blank"
                  rel="noopener noreferrer"
                  variant="s3"
                  underline="hover"
                  sx={{ flexShrink: 0 }}
                >
                  Link
                </Link>
              )}
              {canEdit && (
                <IconButton
                  size="small"
                  aria-label={`Remove ${marker.name}`}
                  onClick={() => setRemoving(marker)}
                >
                  <Iconify icon="solar:trash-bin-trash-linear" width={14} />
                </IconButton>
              )}
            </Stack>
          );
        })}
      </Box>
      <ConfirmDialog
        open={Boolean(removing)}
        onClose={busy ? undefined : () => setRemoving(null)}
        title="Remove this change?"
        content={
          removing
            ? `"${removing.name}" leaves the charts and lanes. You can add it again.`
            : ""
        }
        action={
          <Button
            variant="contained"
            color="error"
            disabled={busy}
            onClick={remove}
            data-testid="why-remove-change-confirm"
          >
            Remove
          </Button>
        }
      />
    </Stack>
  );
}

RecordedChanges.propTypes = {
  projectId: PropTypes.string,
  canEdit: PropTypes.bool.isRequired,
  voice: PropTypes.bool,
};

// How to record each release from CI: the call in both shells, and which
// time to send with it.
// A copied command says so, as the design's toast does.
const copied = () => enqueueSnackbar("Command copied", { variant: "success" });

function CiSection({ id, snippets }) {
  return (
    <Stack gap={2} id={id}>
      <Body>
        {`Record each release of your agent, so it shows in the ${LANE_WORD.agent} lane (${LANE_LABEL.agent}) beside prompt and model changes.`}
      </Body>

      <Heading>Send it from CI</Heading>
      <Body>
        Use a system or user API key from Settings, not the tracing ingest key.
        Keep its two halves in CI secrets named FI_API_KEY and FI_SECRET_KEY.
        The shell example needs curl and jq.
      </Body>
      <CodeBlock
        code={snippets.shell}
        label="Shell (curl)"
        ariaLabel="Copy the shell example"
        onCopy={copied}
      />
      <CodeBlock
        code={snippets.powershell}
        label="PowerShell"
        ariaLabel="Copy the PowerShell example"
        onCopy={copied}
      />

      <Heading>When it went out</Heading>
      <Body>
        AT is an ISO-8601 time in UTC, such as 2026-12-05T10:30:00Z. Pass the
        same AT when a job is retried, so a re-run gets back the marker it
        already added instead of adding another. Take it from a time your CI
        keeps across re-runs, not the clock when the job runs:
      </Body>
      <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
        {PIPELINE_TIMES.map(([ci, where]) => (
          <Typography key={ci} component="li" variant="s1">
            {`${ci}: ${where}`}
          </Typography>
        ))}
      </Box>
      <Body>
        No pipeline time? Use the deploy commit&apos;s committer time instead.
        It can be days old, so use the pipeline time when you can.
      </Body>
      <CodeBlock
        code={COMMIT_TIME_SHELL}
        label="Shell: commit time"
        ariaLabel="Copy the shell commit time"
        onCopy={copied}
      />
      <CodeBlock
        code={COMMIT_TIME_POWERSHELL}
        label="PowerShell: commit time"
        ariaLabel="Copy the PowerShell commit time"
        onCopy={copied}
      />
      <Body>
        A rollback is a new release: add a new marker named for the version you
        rolled back to, at the rollback&apos;s own pipeline time, with metadata
        kind_note set to &quot;rollback&quot;. The examples send it when
        KIND_NOTE is set to rollback.
      </Body>
    </Stack>
  );
}

CiSection.propTypes = {
  id: PropTypes.string.isRequired,
  snippets: PropTypes.shape({
    shell: PropTypes.string.isRequired,
    powershell: PropTypes.string.isRequired,
  }).isRequired,
};

ReleaseMarkerDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string,
  /** The project's workspace, named in the CI call when known. */
  workspaceId: PropTypes.string,
  /** Whether the CI call starts open, as when the Agent lane asks for it. */
  showCi: PropTypes.bool,
  /** The project's name, under the title. */
  projectName: PropTypes.string,
  /** A voice project: its model lane is named for its speech models too. */
  voice: PropTypes.bool,
  /** The lane the Type picker starts on: the Agent lane unless one is asked. */
  lane: PropTypes.string,
};
