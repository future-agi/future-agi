import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { paths } from "src/routes/paths";
import { recentMarkers, useWhyMarkers } from "./whyApi";
import { startExplanation, whyListKeys } from "./whyList";
import ProjectChangesLink from "./ProjectChangesLink";
import { observeGraphScope } from "./observeGraphScope";

const format = (value) =>
  new Date(value).toISOString().slice(0, 16).replace("T", " ");

function ConfirmChange({ body, label, onClose }) {
  const titleId = useId();
  const navigate = useNavigate();
  const client = useQueryClient();
  const mounted = useRef(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [markerId, setMarkerId] = useState("");
  const projectId = body.project_id;
  const query = useWhyMarkers(projectId, { recent: true });
  const markers = recentMarkers(query.data).filter(
    (m) =>
      Date.parse(m.at) >= Date.parse(body.start) &&
      Date.parse(m.at) < Date.parse(body.end),
  );
  const selected = markers.find((m) => m.id === markerId);
  const missing = Boolean(markerId && (!selected || query.isError));
  const count = body.scope?.filters.length || 0;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const submit = async () => {
    if (busy || missing) return;
    setBusy(true);
    setError("");
    try {
      const created = await startExplanation(
        selected
          ? { ...body, compare: "before_marker", marker_id: selected.id }
          : body,
      );
      if (!created?.id) throw new Error("No explanation ID");
      client.invalidateQueries({ queryKey: whyListKeys.list(projectId) });
      if (mounted.current)
        navigate(paths.dashboard.insightsHub.why(projectId, created.id), {
          state: { from: "observe-graph", sourceProjectId: projectId },
        });
    } catch {
      if (mounted.current)
        setError("Could not start the analysis. Check access and retry.");
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <ClosableDialog
      open
      onClose={() => !busy && onClose()}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="xs"
    >
      <DialogTitle id={titleId}>Explain graph change</DialogTitle>
      <DialogContent>
        <Stack gap={1.5}>
          <Typography
            variant="m3"
            sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
          >
            {label}
          </Typography>
          <Typography variant="s1">
            {body.metric.type === "eval_metric"
              ? "Scored evaluations"
              : "Spans"}
            {count > 0 && ` · ${count} active filter${count === 1 ? "" : "s"}`}
            {" · "}
            {body.bucket === "day" ? "Daily" : "Hourly"} UTC buckets
          </Typography>
          {(markers.length > 0 || markerId) && (
            <TextField
              select
              label="Compare"
              size="small"
              value={missing || !markerId ? "auto" : markerId}
              disabled={busy}
              onChange={(e) =>
                setMarkerId(e.target.value === "auto" ? "" : e.target.value)
              }
            >
              <MenuItem value="auto">Detect a change in this window</MenuItem>
              {markers.map((m) => (
                <MenuItem key={m.id} value={m.id}>
                  {m.name} · {format(m.at)} UTC
                </MenuItem>
              ))}
            </TextField>
          )}
          <Typography variant="s1" color="text.secondary">
            {selected
              ? "Centers the comparison on the release. Each side uses the graph duration, up to 21 days, through the latest available data."
              : `${format(body.start)} – ${format(body.end)} UTC · Includes whole buckets at the edges.`}
          </Typography>
          {missing && (
            <Alert severity="warning">
              Release unavailable. Reopen the analysis to refresh.
            </Alert>
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button size="small" color="inherit" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          onClick={submit}
          disabled={busy || missing}
        >
          {busy ? "Starting…" : "Start analysis"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ConfirmChange.propTypes = {
  body: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};

function StartChange({ body, label }) {
  const canRun = useCanStartRuns();
  const [open, setOpen] = useState(false);
  if (!canRun) return null;
  return (
    <>
      <Button color="inherit" size="small" onClick={() => setOpen(true)}>
        Explain change
      </Button>
      {open && (
        <ConfirmChange
          body={body}
          label={label}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}

StartChange.propTypes = {
  body: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
};

export default function ObserveGraphWhy(props) {
  const body = observeGraphScope(props);
  if (!body) return null;
  return (
    <ProjectChangesLink projectId={props.projectId} origin="observe-graph">
      <StartChange
        key={JSON.stringify(body)}
        body={body}
        label={props.metric.label}
      />
    </ProjectChangesLink>
  );
}

ObserveGraphWhy.propTypes = {
  projectId: PropTypes.string,
  trafficLabel: PropTypes.string,
  metric: PropTypes.object.isRequired,
  filters: PropTypes.array,
  interval: PropTypes.string,
  topic: PropTypes.string,
};
