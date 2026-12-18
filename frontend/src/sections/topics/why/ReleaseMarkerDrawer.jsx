import React, { useEffect, useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  IconButton,
  Link,
  ListSubheader,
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
  LANE_ICON,
  LANE_LABEL,
  LANE_WORD,
  MARKER_DEPLOYMENT_KINDS,
  MARKER_KIND_TITLE,
  deleteMarker,
  formatWhen,
  httpLink,
  markerAddedMessage,
  markerPowerShellSnippet,
  markerShellSnippet,
  recordMarker,
  useRecordedChanges,
  whyKeys,
} from "./whyApi";

// "Mark a change": a deploy, flag or outage the lanes can't see, added by
// hand with its name, time and type, and, under "Send from CI", how to
// record each release of the agent from CI with one HTTP call, so it shows
// in the Agent lane. The snippets name the key variables and never show a
// key. Anyone can copy them; only editors can use the form. A change added
// here shows on the project's charts at once and is checked by the
// explanations started from then on; a saved explanation keeps the
// snapshot it was read with.

const DRAWER_TITLE = "Mark a change";

const NAME_MAX = 128;

// The form's types, in the picker's order.
const KIND_TITLE = MARKER_KIND_TITLE;
// The lanes a change other than a deployment is marked in, in the strip's
// order.
const LANE_KINDS = [
  "prompt",
  "model",
  "tool",
  "kb",
  "gateway",
  "eval",
  "traffic",
];
const OTHER_ICON = "solar:widget-linear";

// A change type in the picker: its lane's icon, then its name.
function KindOption({ icon, title }) {
  return (
    <Stack direction="row" alignItems="center" gap={1}>
      <Iconify
        icon={icon}
        width={16}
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

function ManualForm({ projectId, canEdit }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [kind, setKind] = useState("release");
  const [details, setDetails] = useState({});
  const detailsField = (key, label, limit = 120) => (
    <TextField
      label={label}
      size="small"
      disabled={!canEdit || busy}
      value={details[key] || ""}
      onChange={(event) =>
        setDetails({ ...details, [key]: event.target.value })
      }
      inputProps={{ maxLength: limit }}
    />
  );
  const isDeployment = MARKER_DEPLOYMENT_KINDS.includes(kind);
  const [when, setWhen] = useState(() => localInputValue(new Date()));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [recorded, setRecorded] = useState("");
  const trimmed = name.trim();
  const at = isoOf(when);
  const validURL = () => {
    if (!details.url?.trim()) return true;
    try {
      const parsed = new URL(details.url.trim());
      // A web link, as the API takes one (http or https).
      return (
        ["http:", "https:"].includes(parsed.protocol) &&
        !parsed.username &&
        !parsed.password &&
        !parsed.search &&
        !parsed.hash
      );
    } catch {
      return false;
    }
  };
  const ready =
    canEdit &&
    !busy &&
    Boolean(projectId) &&
    Boolean(trimmed) &&
    Boolean(at) &&
    validURL();

  const submit = async (event) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError("");
    setRecorded("");
    try {
      const metadata = Object.fromEntries(
        Object.entries(details)
          .map(([k, v]) => [k, v.trim()])
          .filter(([, v]) => v),
      );
      if (Object.keys(metadata).length || (isDeployment && kind !== "release"))
        metadata.component = kind;
      const marker = await recordMarker({
        projectId,
        name: trimmed,
        at,
        ...(isDeployment ? {} : { kind }),
        ...(Object.keys(metadata).length ? { metadata } : {}),
      });
      const added = marker?.name || trimmed;
      setRecorded(added);
      enqueueSnackbar(markerAddedMessage(added, kind), { variant: "success" });
      setName("");
      setDetails({});
      queryClient.invalidateQueries({ queryKey: ["why", "explanation"] });
      // Every list of the project's releases reads again, so the charts on
      // the page draw the new one.
      queryClient.invalidateQueries({
        queryKey: whyKeys.projectMarkers(projectId),
      });
    } catch (err) {
      setError(
        actionErrorMessage(err, { fallback: "Couldn't add this release." }),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <Stack
      component="form"
      gap={1.5}
      onSubmit={submit}
      aria-label="Add a release by hand"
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
        label={isDeployment ? "Release name" : "Change name"}
        value={name}
        onChange={(event) => setName(event.target.value)}
        disabled={!canEdit}
        inputProps={{ maxLength: NAME_MAX }}
      />
      <TextField
        size="small"
        type="datetime-local"
        label="When it went out (your local time)"
        value={when}
        onChange={(event) => setWhen(event.target.value)}
        disabled={!canEdit}
        InputLabelProps={{ shrink: true }}
      />
      <TextField
        select
        size="small"
        label="Change type"
        value={kind}
        disabled={!canEdit || busy}
        onChange={(event) => setKind(event.target.value)}
      >
        {/* The lanes, by their names and icons, as the design's picker
            has them; a deployment's kinds sit under the Agent lane. */}
        <ListSubheader>{LANE_LABEL.agent}</ListSubheader>
        {MARKER_DEPLOYMENT_KINDS.map((key) => (
          <MenuItem key={key} value={key}>
            <KindOption icon={LANE_ICON.agent} title={KIND_TITLE[key]} />
          </MenuItem>
        ))}
        <ListSubheader>Other lanes</ListSubheader>
        {LANE_KINDS.map((key) => (
          <MenuItem key={key} value={key}>
            <KindOption icon={LANE_ICON[key]} title={LANE_LABEL[key]} />
          </MenuItem>
        ))}
        <MenuItem value="other">
          <KindOption icon={OTHER_ICON} title={KIND_TITLE.other} />
        </MenuItem>
      </TextField>
      <Stack direction={{ xs: "column", sm: "row" }} gap={1}>
        {detailsField(
          "previous",
          kind === "code" ? "Previous commit" : "Previous version",
        )}
        {detailsField(
          "current",
          kind === "code" ? "New commit" : "New version",
        )}
      </Stack>
      {detailsField("summary", "What changed (optional)", 240)}
      {detailsField("url", "Change link (optional)", 240)}
      {!validURL() && (
        <Typography variant="s1" color="error.main">
          Use a web link (http or https) without credentials, query parameters
          or fragments.
        </Typography>
      )}
      <Box>
        <Button
          type="submit"
          variant="contained"
          color="primary"
          size="small"
          disabled={!ready}
        >
          {isDeployment ? "Add release" : "Add change"}
        </Button>
      </Box>
      {recorded && (
        <Typography variant="s3" role="status">
          {`Added ${recorded}.`}
        </Typography>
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
    </Stack>
  );
}

ManualForm.propTypes = {
  projectId: PropTypes.string,
  canEdit: PropTypes.bool.isRequired,
};

export default function ReleaseMarkerDrawer({
  open,
  onClose,
  projectId,
  workspaceId,
  showCi = false,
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
      <Stack
        gap={2}
        sx={{ p: 3, minHeight: 0, height: "100%", overflowY: "auto" }}
        data-testid="why-marker-drawer"
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          gap={1}
        >
          <Typography id={titleId} variant="m1" component="h2">
            {DRAWER_TITLE}
          </Typography>
          <IconButton aria-label="Close" onClick={onClose}>
            <Iconify icon="solar:close-linear" />
          </IconButton>
        </Stack>
        <Body>
          A deploy, flag or outage we can&apos;t see. It shows on this
          project&apos;s charts and in its lane.
        </Body>

        {/* One form per project: another project starts with an empty one. */}
        <ManualForm
          key={projectId ?? ""}
          projectId={projectId}
          canEdit={canEdit}
        />
        {open && <RecordedChanges projectId={projectId} canEdit={canEdit} />}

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
                width={14}
              />
            }
          >
            {ciOpen ? "Hide CI call" : "Send from CI"}
          </Button>
        </Box>
        {ciOpen && <CiSection id={ciId} snippets={snippets} />}
      </Stack>
    </SideDrawer>
  );
}

// The kind a recorded change was added as, in the form's words; a release
// sent with a component says which.
function kindTitle(marker) {
  const component = marker?.metadata?.component;
  if (marker?.kind === "release" && KIND_TITLE[component]) {
    return KIND_TITLE[component];
  }
  return KIND_TITLE[marker?.kind] ?? "Change";
}

// The changes recorded for the project, newest first: each with its kind
// and day, its link when it carries an http(s) one, and for editors a way
// to remove it (after a confirmation). Nothing while none are recorded.
function RecordedChanges({ projectId, canEdit }) {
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
                {[kindTitle(marker), formatWhen(marker.at)]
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
                  <Iconify icon="solar:trash-bin-trash-linear" width={16} />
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
};
