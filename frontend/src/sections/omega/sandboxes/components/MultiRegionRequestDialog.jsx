import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { Events } from "src/utils/Mixpanel/EventNames";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";

import { currentScope } from "../../code/target";
import {
  CONCURRENCY_TIERS,
  WORKLOAD_OPTIONS,
  getActiveRegion,
  getComingSoonRegions,
  saveRequestedRegions,
} from "../lib/regions";

const MAX_NOTES_LENGTH = 500;

export default function MultiRegionRequestDialog({
  open,
  onClose,
  preselectedRegion = null,
  surface = "list_page",
  onSubmitted = null,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  const fallbackScope = currentScope();
  const organizationId = currentOrganizationId || fallbackScope.organizationId;
  const workspaceId = currentWorkspaceId || fallbackScope.workspaceId;

  const activeRegion = useMemo(() => getActiveRegion(), []);
  const comingSoonRegions = useMemo(() => getComingSoonRegions(), []);

  const [selectedRegions, setSelectedRegions] = useState([]);
  const [concurrency, setConcurrency] = useState("25-100");
  const [workload, setWorkload] = useState("ai_coding_agents");
  const [notes, setNotes] = useState("");
  const [regionError, setRegionError] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const trackedOpenRef = useRef(false);

  useEffect(() => {
    if (!open) {
      trackedOpenRef.current = false;
      return;
    }
    const validPreselect = comingSoonRegions.some(
      (r) => r.id === preselectedRegion,
    )
      ? [preselectedRegion]
      : [];
    setSelectedRegions(validPreselect);
    setConcurrency("25-100");
    setWorkload("ai_coding_agents");
    setNotes("");
    setRegionError("");
    setSubmitted(false);

    if (!trackedOpenRef.current) {
      trackedOpenRef.current = true;
      trackPostHogEvent(Events.sandboxMultiRegionRequestOpened, {
        surface,
        current_region: activeRegion.id,
        preselected_region: validPreselect[0] || null,
        organization_id: organizationId || null,
        workspace_id: workspaceId || null,
      });
    }
  }, [
    open,
    preselectedRegion,
    surface,
    activeRegion.id,
    comingSoonRegions,
    organizationId,
    workspaceId,
  ]);

  const toggleRegion = (regionId) => {
    setRegionError("");
    setSelectedRegions((prev) =>
      prev.includes(regionId)
        ? prev.filter((id) => id !== regionId)
        : [...prev, regionId],
    );
  };

  const handleSubmit = (event) => {
    event.preventDefault();
    if (selectedRegions.length === 0) {
      setRegionError("Select at least one region to request access.");
      return;
    }
    const trimmedNotes = notes.trim().slice(0, MAX_NOTES_LENGTH);
    trackPostHogEvent(Events.sandboxMultiRegionAccessRequested, {
      requested_regions: selectedRegions,
      primary_region: selectedRegions[0],
      region_count: selectedRegions.length,
      current_region: activeRegion.id,
      expected_concurrency: concurrency,
      use_case: workload,
      compliance_notes: trimmedNotes || null,
      has_notes: trimmedNotes.length > 0,
      surface,
      organization_id: organizationId || null,
      workspace_id: workspaceId || null,
    });

    const updated = saveRequestedRegions(
      organizationId,
      workspaceId,
      selectedRegions,
    );
    onSubmitted?.(updated);
    setSubmitted(true);
    enqueueSnackbar(
      "Access request submitted — we'll notify you as these regions launch.",
      { variant: "success" },
    );
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      PaperProps={{
        sx: { borderRadius: 2, bgcolor: "background.paper" },
        "data-testid": "multi-region-request-dialog",
      }}
    >
      <DialogTitle sx={{ pb: 1 }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <Typography typography="m1" fontWeight={600}>
            Request multi-region sandbox access
          </Typography>
          <Chip size="small" label="Coming soon" variant="outlined" />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ mt: 0.5 }}>
          Your workspace currently runs in {activeRegion.name} (
          {activeRegion.location}). Pick the regions you need next and we will
          prioritize rollout based on demand.
        </Typography>
      </DialogTitle>

      <Box component="form" onSubmit={handleSubmit} noValidate>
        <DialogContent
          sx={{ display: "flex", flexDirection: "column", gap: 2.25, pt: 1 }}
        >
          {submitted ? (
            <Alert
              severity="success"
              data-testid="multi-region-request-success"
            >
              Access request submitted for{" "}
              {selectedRegions
                .map(
                  (id) =>
                    comingSoonRegions.find((r) => r.id === id)?.name || id,
                )
                .join(", ")}
              . We will notify your organization as these regions launch.
            </Alert>
          ) : (
            <>
              <Box>
                <Typography
                  typography="s1"
                  fontWeight={500}
                  color="text.primary"
                  sx={{ mb: 1 }}
                >
                  Regions needed
                </Typography>
                <Box
                  sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}
                  role="group"
                  aria-label="Select upcoming sandbox regions"
                  data-testid="multi-region-chip-group"
                >
                  {comingSoonRegions.map((region) => {
                    const active = selectedRegions.includes(region.id);
                    return (
                      <Chip
                        key={region.id}
                        label={`${region.name} · ${region.location}`}
                        clickable
                        color={active ? "primary" : "default"}
                        variant={active ? "filled" : "outlined"}
                        aria-pressed={active}
                        onClick={() => toggleRegion(region.id)}
                        data-testid={`region-request-chip-${region.id}`}
                      />
                    );
                  })}
                </Box>
                {regionError && (
                  <Typography
                    typography="s3"
                    color="error.main"
                    role="alert"
                    data-testid="multi-region-region-error"
                    sx={{ mt: 0.75 }}
                  >
                    {regionError}
                  </Typography>
                )}
              </Box>

              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                  gap: 2,
                }}
              >
                <TextField
                  select
                  size="small"
                  label="Expected concurrent sandboxes"
                  value={concurrency}
                  onChange={(e) => setConcurrency(e.target.value)}
                  inputProps={{ "data-testid": "multi-region-concurrency" }}
                >
                  {CONCURRENCY_TIERS.map((tier) => (
                    <MenuItem key={tier.value} value={tier.value}>
                      {tier.label}
                    </MenuItem>
                  ))}
                </TextField>

                <TextField
                  select
                  size="small"
                  label="Primary workload"
                  value={workload}
                  onChange={(e) => setWorkload(e.target.value)}
                  inputProps={{ "data-testid": "multi-region-workload" }}
                >
                  {WORKLOAD_OPTIONS.map((option) => (
                    <MenuItem key={option.value} value={option.value}>
                      {option.label}
                    </MenuItem>
                  ))}
                </TextField>
              </Box>

              <TextField
                size="small"
                multiline
                minRows={2}
                maxRows={4}
                label="Compliance, residency, or latency notes (optional)"
                placeholder="e.g. GDPR EU residency, <30ms from Mumbai API, private VPC peering"
                value={notes}
                onChange={(e) =>
                  setNotes(e.target.value.slice(0, MAX_NOTES_LENGTH))
                }
                helperText={`${notes.length}/${MAX_NOTES_LENGTH} · Do not paste secrets or API keys.`}
                inputProps={{
                  maxLength: MAX_NOTES_LENGTH,
                  "data-testid": "multi-region-notes",
                }}
              />
            </>
          )}
        </DialogContent>

        <DialogActions sx={{ px: 3, pb: 2.25 }}>
          {submitted ? (
            <Button
              variant="contained"
              size="small"
              onClick={onClose}
              data-testid="multi-region-done"
            >
              Done
            </Button>
          ) : (
            <>
              <Button color="inherit" size="small" onClick={onClose}>
                Cancel
              </Button>
              <Button
                type="submit"
                variant="contained"
                size="small"
                data-testid="multi-region-submit"
              >
                Request access
              </Button>
            </>
          )}
        </DialogActions>
      </Box>
    </ClosableDialog>
  );
}

MultiRegionRequestDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  preselectedRegion: PropTypes.string,
  surface: PropTypes.string,
  onSubmitted: PropTypes.func,
};
