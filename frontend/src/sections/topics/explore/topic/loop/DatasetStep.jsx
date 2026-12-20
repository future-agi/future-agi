import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { Box, Button, Tooltip, Typography } from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import {
  createTopicDataset,
  deleteDataset,
  fetchCases,
  loopKeys,
} from "./loopApi";
import {
  DATASET_COLUMNS,
  DATASET_COLUMN_LIST,
  FAILING_CAP,
  PASSING_CAP,
  datasetError,
  datasetName,
  expectedCases,
} from "./loopModel";
import { CreatedDrawer, LoopStep } from "./LoopParts";
import { SplitBar } from "./LoopVisuals";

// Step 2, Build dataset (topic.js:399-430): up to 200 of the topic's cases
// that went wrong and 50 that went right, in six columns, named "<topic> ·
// cases from <day>". It is done when that dataset exists.

const datasetPath = (id) => `/dashboard/develop/${id}?tab=data`;

function Columns() {
  return (
    <Tooltip title={DATASET_COLUMN_LIST} arrow describeChild>
      <Box
        component="span"
        tabIndex={0}
        sx={{
          textDecoration: "underline dotted",
          textUnderlineOffset: "2px",
          cursor: "default",
        }}
      >
        {DATASET_COLUMNS.length} columns
      </Box>
    </Tooltip>
  );
}

export default function DatasetStep({
  n,
  projectId,
  topic,
  window,
  unit,
  units,
  dataset,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [view, setView] = useState(false);
  const name = datasetName(topic.name, window.end);
  const saved = dataset.data;
  const datapoints = Number(
    saved?.number_of_datapoints ?? saved?.numberOfDatapoints,
  );
  const readKey = loopKeys.dataset(projectId, topic.name);
  const cases = useQuery({
    queryKey: [
      "topics-live-loop",
      "cases",
      projectId,
      topic.id,
      window.start,
      window.end,
      window.cohort ?? null,
    ],
    enabled: open,
    queryFn: ({ signal }) =>
      fetchCases({ projectId, topicId: topic.id, window, signal }),
    staleTime: 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
  const picked = cases.data;

  const openView = () => setView(true);
  const confirm = async () => {
    if (!picked?.ids.length) return;
    setBusy(true);
    setError(null);
    try {
      await createTopicDataset({
        projectId,
        name,
        ids: picked.ids,
        unit,
        columns: DATASET_COLUMNS,
      });
      onClose();
      // Datasets copies a session's turns, one row each (a root span per
      // trace), so the toast names the sessions it was built from and says
      // so rather than promising one row per session.
      enqueueSnackbar(
        `Dataset built from ${formatCount(picked.ids.length)} ${units.many} in “${name}”${unit === "sessions" ? ", one row per turn" : ""}.`,
        {
          variant: "success",
          action: () => (
            <Button color="inherit" size="small" onClick={openView}>
              View in Datasets
            </Button>
          ),
        },
      );
    } catch (failure) {
      setError(datasetError(failure, units.many));
    } finally {
      setBusy(false);
      queryClient.invalidateQueries({ queryKey: readKey });
    }
  };

  const undo = async () => {
    await deleteDataset(saved.id);
    await queryClient.invalidateQueries({ queryKey: readKey });
    enqueueSnackbar(`Undone. “${saved.name}” was removed from Datasets.`, {
      variant: "success",
    });
  };

  const rows = expectedCases(topic);
  let meta = `${formatCount(rows)} cases`;
  let tip = `${formatCount(FAILING_CAP)} that went wrong and ${formatCount(PASSING_CAP)} that went right at most, with inputs and outputs. Lands in Datasets as “${name}”.`;
  let onClick = onOpen;
  if (dataset.isLoading) meta = "Checking…";
  else if (dataset.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => dataset.refetch();
  } else if (saved) {
    tip = "Done. Click to view it. Lands in Datasets.";
    onClick = openView;
  }
  const count = picked ? picked.ids.length : null;

  return (
    <>
      <LoopStep
        n={n}
        title="Build dataset"
        meta={meta}
        done={Boolean(saved)}
        tip={tip}
        onClick={onClick}
        unavailable={dataset.isLoading}
        flash={flash}
      />
      {open && (
        <ConfirmStepDrawer
          open
          onClose={onClose}
          title="Build dataset"
          subtitle={topic.name}
          projectId={projectId}
          loading={cases.isLoading}
          loadError={cases.isError ? "The cases couldn't be read." : null}
          onRetry={() => cases.refetch()}
          visual={
            picked ? (
              <SplitBar
                label={`${formatCount(count)} cases`}
                fail={picked.wrong.length}
                pass={picked.right.length}
                failLabel="Wrong"
                passLabel="Right"
              />
            ) : null
          }
          rows={[
            { label: "Name", value: name },
            {
              label: "Cases",
              value: picked
                ? `${formatCount(picked.wrong.length)} that went wrong + ${formatCount(picked.right.length)} that went right`
                : "–",
            },
            { label: "Columns", value: <Columns /> },
            // Copying stored cases reads no model.
            { label: "Credits", value: "None" },
          ]}
          notice={
            picked && !count ? "No cases in this topic in this window." : null
          }
          error={error}
          busy={busy}
          confirmLabel="Build dataset"
          confirmTip={`It appears in Datasets as “${name}”, ready for experiments and simulations.`}
          confirmDisabled={!count}
          onConfirm={confirm}
        >
          <Typography variant="s1" color="text.secondary">
            {unit === "sessions"
              ? "Copies each turn of these sessions as a row: its root inputs and outputs, with its model, trace, cost and latency."
              : "Copies each case's root inputs and outputs, with its model, trace, cost and latency."}
          </Typography>
        </ConfirmStepDrawer>
      )}
      {view && saved && (
        <CreatedDrawer
          open
          onClose={() => setView(false)}
          title={`Dataset “${saved.name}”`}
          where="Datasets"
          rows={[
            { label: "Name", value: saved.name },
            {
              label: "Rows",
              // Datasets fills the rows in the background: none yet means
              // it is still building, not that it is empty.
              value:
                datapoints > 0
                  ? formatCount(datapoints)
                  : "Building… the rows appear when it finishes",
            },
            { label: "Columns", value: <Columns /> },
          ]}
          openLabel="Open in Datasets"
          onOpen={() => navigate(datasetPath(saved.id))}
          onUndo={undo}
        />
      )}
    </>
  );
}

DatasetStep.propTypes = {
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  window: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  dataset: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
