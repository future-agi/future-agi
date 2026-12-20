import React from "react";
import PropTypes from "prop-types";
import {
  Alert,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Chip,
  Stack,
  Typography,
  Box,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";
import { fmtCount } from "src/sections/common/format/fmt";
import { deleteConfirmCopy } from "./datasetList";
import { useDatasetDeleteDependencies } from "./hooks/useDatasetDeleteDependencies";

const ConfirmDeleteDatasets = ({
  open,
  onClose,
  onConfirm,
  onExport,
  isLoading,
  datasets,
}) => {
  const hasDatasets = Array.isArray(datasets) && datasets.length > 0;
  const liveDeps = useDatasetDeleteDependencies(datasets, {
    enabled: Boolean(open && hasDatasets),
  });
  const copy = hasDatasets
    ? deleteConfirmCopy(datasets, {
        leaderboards: liveDeps.leaderboards,
        results: liveDeps.results,
      })
    : null;
  const deps = copy?.dependencies ?? {
    experiments: 0,
    versions: 0,
    derivedDatasets: 0,
    leaderboards: null,
    results: null,
  };
  const depChips = [
    deps.experiments > 0
      ? { key: "experiments", label: fmtCount(deps.experiments, "experiment") }
      : null,
    deps.versions > 0
      ? { key: "versions", label: fmtCount(deps.versions, "version") }
      : null,
    deps.derivedDatasets > 0
      ? {
          key: "derivedDatasets",
          label: fmtCount(deps.derivedDatasets, "derived dataset"),
        }
      : null,
    deps.leaderboards != null && deps.leaderboards > 0
      ? {
          key: "leaderboards",
          label: fmtCount(deps.leaderboards, "leaderboard"),
        }
      : null,
    deps.results != null && deps.results > 0
      ? { key: "results", label: fmtCount(deps.results, "stored result") }
      : null,
  ].filter(Boolean);

  const hasConfirmedImpact =
    (deps.leaderboards ?? 0) > 0 || (deps.results ?? 0) > 0;
  const showImpactWarning =
    hasDatasets &&
    (hasConfirmedImpact || liveDeps.loading || Boolean(copy?.hasUnknownDownstream));
  const impactWarningMessage = hasConfirmedImpact
    ? "Leaderboards referencing this dataset will lose rankings and stored results will stop working once deleted."
    : liveDeps.loading
      ? "Checking linked leaderboards and stored results. Any leaderboards or stored results referencing this dataset will stop working once deleted."
      : "Could not verify linked leaderboards or stored results. Any leaderboards or stored results referencing this dataset will stop working once deleted. Export a backup first.";

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      aria-labelledby="confirm-dialog-title"
      aria-describedby="confirm-dialog-description"
    >
      <DialogTitle
        id="confirm-dialog-title"
        sx={{
          gap: "10px",
          display: "flex",
          flexDirection: "column",
          padding: 2,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Iconify
              icon="solar:trash-bin-trash-bold"
              sx={{ color: "text.primary" }}
            />
            <Typography variant="h6">
              {copy?.title || "Delete Dataset"}
            </Typography>
          </Box>
        </Box>
      </DialogTitle>

      <DialogContent
        id="confirm-dialog-description"
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography fontSize={14} color="text.secondary">
          {copy?.body || "Are you sure you want to delete all selected datasets?"}
        </Typography>

        {depChips.length > 0 && (
          <Stack
            direction="row"
            spacing={0.75}
            flexWrap="wrap"
            useFlexGap
            data-testid="dataset-delete-dependencies"
          >
            {depChips.map((chip) => (
              <Chip
                key={chip.key}
                size="small"
                variant="outlined"
                color={
                  chip.key === "leaderboards" || chip.key === "results"
                    ? "warning"
                    : "default"
                }
                label={chip.label}
              />
            ))}
          </Stack>
        )}

        {showImpactWarning && (
          <Alert
            severity="warning"
            variant="outlined"
            data-testid="dataset-delete-impact-warning"
          >
            {impactWarningMessage}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ padding: 2 }}>
        {onExport && (
          <Button
            onClick={onExport}
            variant="outlined"
            color="inherit"
            data-testid="dataset-delete-export"
            sx={{ mr: "auto" }}
          >
            Export backup
          </Button>
        )}
        <Button onClick={onClose} variant="outlined">
          {copy?.blocked ? "Close" : "Cancel"}
        </Button>
        {!copy?.blocked && (
          <LoadingButton
            loading={isLoading}
            onClick={onConfirm}
            variant="contained"
            autoFocus
            color="error"
          >
            {copy?.confirmLabel || "Delete"}
          </LoadingButton>
        )}
      </DialogActions>
    </ClosableDialog>
  );
};

ConfirmDeleteDatasets.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onConfirm: PropTypes.func,
  onExport: PropTypes.func,
  isLoading: PropTypes.bool,
  datasets: PropTypes.arrayOf(PropTypes.object),
};

export default ConfirmDeleteDatasets;
