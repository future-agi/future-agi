// Classification setup (W5-4 B3), one per dataset: Truth [column], Predicted
// [output.intent], Positive class (optional), with the labels found in the
// data for the picked column, and an optional map from predicted labels the
// truth column never uses onto its labels. Save PUTs the setup.
import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import { useDebounce } from "src/hooks/use-debounce";
import { apiErrorText } from "src/sections/common/Analysis/workbench/w5Api";
import { analysisRouteOffered } from "src/sections/common/Collab/routeOffer";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import {
  CLASSIFICATION_KEY,
  PREDICTED_HELP,
  unmatchedLabels,
} from "./classificationModel";
const NONE = "__none__";

export default function ClassificationSetupDialog({
  open,
  onClose,
  datasetId,
  runIds,
  columns,
  setup,
}) {
  const qc = useQueryClient();
  const positiveClassId = useId();
  const path = datasetId
    ? uncontractedApiPath("/model-hub/datasets/{dataset_id}/classification/", {
        dataset_id: datasetId,
      })
    : null;
  // No classification route in this build: nothing is asked or saved.
  const offered = analysisRouteOffered("classification");
  const [draft, setDraft] = useState({
    truth_column: setup?.truth_column ?? "",
    predicted: setup?.predicted ?? "output",
    positive: setup?.positive ?? NONE,
    label_map: setup?.label_map ?? {},
  });
  const predicted = useDebounce(draft.predicted, 250);
  const preview = useQuery({
    queryKey: [
      CLASSIFICATION_KEY,
      datasetId,
      "draft",
      runIds.join(","),
      draft.truth_column,
      predicted,
    ],
    queryFn: () =>
      axios.get(path, {
        params: {
          runs: runIds.join(","),
          truth_column: draft.truth_column,
          predicted,
        },
      }),
    select: (res) => res?.data?.result,
    enabled: Boolean(path && draft.truth_column && runIds.length) && offered,
    retry: false,
  });
  const previewUnavailable =
    preview.isError &&
    [409, 503].includes(
      preview.error?.statusCode ?? preview.error?.response?.status,
    );
  const previewInvalid = preview.isError && !previewUnavailable;
  const predictedPath = draft.predicted.trim();
  const validPredicted =
    predictedPath.length <= 512 &&
    /^output(?:\.[A-Za-z_][A-Za-z0-9_]*)*$/.test(predictedPath);
  const validTruth = columns.some((c) => c.id === draft.truth_column);
  const save = useMutation({
    mutationFn: (body) =>
      offered
        ? axios.put(path, body)
        : Promise.reject(new Error(NOT_IN_RELEASE)),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: [CLASSIFICATION_KEY, datasetId] });
      onClose(true);
    },
  });
  const savedLabels = [
    ...(draft.positive === NONE ? [] : [draft.positive]),
    ...Object.values(draft.label_map),
  ];
  const labels = [
    ...new Set([...(preview.data?.truth_labels ?? []), ...savedLabels]),
  ];
  // A run subset cannot remove dataset-wide mappings or their target labels.
  const unmatched = [
    ...new Set([
      ...Object.keys(draft.label_map),
      ...unmatchedLabels(
        preview.data?.predicted_labels,
        preview.data?.truth_labels,
      ),
    ]),
  ];
  const mapTo = (from, to) =>
    setDraft((d) => {
      const next = { ...d.label_map };
      if (to === NONE) delete next[from];
      else next[from] = to;
      return { ...d, label_map: next };
    });
  const parsed = preview.data
    ? Object.values(preview.data.runs ?? {}).reduce((s, r) => s + r.n, 0)
    : null;
  const set = (k) => (e) => setDraft((d) => ({ ...d, [k]: e.target.value }));
  return (
    <ClosableDialog
      open={open}
      onClose={() => onClose(false)}
      maxWidth="sm"
      fullWidth
    >
      <DialogTitle>Classification setup</DialogTitle>
      <DialogContent>
        <Stack gap={2} sx={{ pt: 1 }}>
          <TextField
            select
            size="small"
            label="Truth"
            value={draft.truth_column}
            onChange={set("truth_column")}
            inputProps={{ "aria-label": "Truth" }}
            helperText="The column that holds the right label"
          >
            {columns.map((c) => (
              <MenuItem key={c.id} value={c.id}>
                {c.name}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            size="small"
            label="Predicted"
            value={draft.predicted}
            onChange={set("predicted")}
            helperText={
              previewInvalid ? apiErrorText(preview.error) : PREDICTED_HELP
            }
            error={!validPredicted || previewInvalid}
            inputProps={{
              "aria-label": "Predicted",
              spellCheck: false,
              style: { fontFamily: "monospace" },
            }}
          />
          <TextField
            select
            id={positiveClassId}
            size="small"
            label="Positive class"
            helperText="Optional"
            value={labels.includes(draft.positive) ? draft.positive : NONE}
            onChange={set("positive")}
            SelectProps={{
              SelectDisplayProps: {
                "aria-labelledby": `${positiveClassId}-label`,
              },
            }}
          >
            <MenuItem value={NONE}>None (every class counts the same)</MenuItem>
            {labels.map((l) => (
              <MenuItem key={l} value={l}>
                {l}
              </MenuItem>
            ))}
          </TextField>
          {previewUnavailable && (
            <Typography role="status" typography="s2" color="text.secondary">
              Preview unavailable: {apiErrorText(preview.error)} You can still
              save a valid setup.
            </Typography>
          )}
          {draft.truth_column && preview.data && (
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="classification-labels"
            >
              {`Labels: from the preview (${preview.data.truth_labels?.length ?? 0}) · ${parsed} predictions read on the runs in view`}
            </Typography>
          )}
          {draft.truth_column && unmatched.length > 0 && (
            <Stack gap={1} data-testid="classification-label-map">
              <Typography typography="s2">
                Map predicted labels (optional). Saved mappings apply to every
                run.
              </Typography>
              {unmatched.map((from) => (
                <Stack key={from} direction="row" alignItems="center" gap={1}>
                  <Typography
                    typography="s2"
                    sx={{ minWidth: 140, fontFamily: "monospace" }}
                  >
                    {from}
                  </Typography>
                  <Typography typography="s2" color="text.secondary">
                    counts as
                  </Typography>
                  <TextField
                    select
                    size="small"
                    value={draft.label_map[from] ?? NONE}
                    onChange={(e) => mapTo(from, e.target.value)}
                    inputProps={{ "aria-label": `Map ${from}` }}
                    sx={{ minWidth: 200 }}
                  >
                    <MenuItem value={NONE}>itself (no match)</MenuItem>
                    {labels.map((l) => (
                      <MenuItem key={l} value={l}>
                        {l}
                      </MenuItem>
                    ))}
                  </TextField>
                </Stack>
              ))}
            </Stack>
          )}
          {save.isError && (
            <Typography typography="s2" color="error.main">
              {apiErrorText(save.error)}
            </Typography>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={() => onClose(false)}>Cancel</Button>
        <Button
          variant="contained"
          disabled={
            !offered ||
            !validTruth ||
            !validPredicted ||
            previewInvalid ||
            save.isPending
          }
          onClick={() =>
            save.mutate({
              truth_column: draft.truth_column,
              predicted: predictedPath,
              positive: draft.positive === NONE ? null : draft.positive,
              label_map: draft.label_map,
            })
          }
        >
          Save setup
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ClassificationSetupDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  datasetId: PropTypes.string.isRequired,
  runIds: PropTypes.array.isRequired,
  columns: PropTypes.array.isRequired,
  setup: PropTypes.object,
};
