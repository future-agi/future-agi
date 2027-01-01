import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { Box, Button, Tooltip, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  createTopicDataset,
  deleteDataset,
  fetchDatasetColumns,
  useRefreshLoop,
} from "./loopApi";
import {
  CASES,
  VIEW_MS,
  SHORT,
  caseCounts,
  counted,
  datasetColumns,
  datasetError,
  datasetKept,
  datasetName,
  hollow,
  makerWords,
} from "./loopModel";
import { useUndo } from "./LoopParts";
import { SplitBar } from "./LoopVisuals";

// Build tests, as a dataset (topic.js:399-430): up to 200 of the topic's
// cases that went wrong and 50 that went right, one row for each of their
// turns, named "<topic> · cases from <day>". A topic has one; once built,
// the same place shows it, with Undo.

const datasetPath = (id) => `/dashboard/develop/${id}?tab=data`;
const BUILT_MESSAGE = "topic-dataset-built";
const ROWS = Object.freeze({ one: "row", many: "rows" });

// Each dataset as the app first read it. The page reads it again all the time,
// so what it shows now can't say whether somebody changed it meanwhile; nor
// may a second press of Undo take a change for how it always was.
const firstReads = new WeakMap();
function firstRead(client, dataset) {
  if (!firstReads.has(client)) firstReads.set(client, new Map());
  const reads = firstReads.get(client);
  if (!reads.has(dataset.id)) reads.set(dataset.id, dataset);
  return reads.get(dataset.id);
}

function Columns({ columns }) {
  const names = columns.map((column) => column.col_name).join(", ");
  return (
    <Tooltip title={names} arrow describeChild>
      <Box
        component="span"
        tabIndex={0}
        sx={{
          textDecoration: "underline dotted",
          textUnderlineOffset: "2px",
          cursor: "default",
        }}
      >
        {columns.length} columns
      </Box>
    </Tooltip>
  );
}
Columns.propTypes = { columns: PropTypes.array.isRequired };

/** "200 of 721 that went wrong + 50 of 280 that went right". */
function casesWords(picked, topic, lens) {
  const all = caseCounts(topic, lens);
  const part = (taken, of, words) =>
    `${formatCount(taken)}${of > taken ? ` of ${formatCount(of)}` : ""} ${words}`;
  if (lens === SHORT)
    return part(picked.wrong.length, all.wrong, "that show it");
  return [
    part(picked.wrong.length, all.wrong, "that went wrong"),
    part(picked.right.length, all.right, "that went right"),
  ].join(" + ");
}

/** Rows while they come in: "851 of 1,351 so far". */
function rowsWords(dataset) {
  if (dataset.filling)
    return `${formatCount(dataset.rows)} of ${formatCount(dataset.expected_rows)} so far`;
  const missing = dataset.expected_rows - dataset.rows;
  return missing > 0
    ? `${formatCount(dataset.rows)} (${formatCount(missing)} could not be copied)`
    : formatCount(dataset.rows);
}

/** Why the dataset there is holds no row, and what building again does. */
function emptyWords({ name, expected_rows: missing, made_by: madeBy }, user) {
  const why =
    missing > 0
      ? `none of its ${formatCount(missing)} rows could be copied`
      : "its rows were removed";
  return `${makerWords(madeBy, user)}The dataset built before, “${name}”, is empty: ${why}. Building again takes its place.`;
}

/**
 * What the drawer shows for the dataset choice: ConfirmStepDrawer's props.
 * `cases` is the topic's cases (useTopicCases), `made` the dataset there is as
 * `loop` (useTopicLoop) read it. One that stayed empty is no dataset: the step
 * builds it again.
 */
export function useDatasetChoice({
  projectId,
  topic,
  lens,
  window,
  unit,
  units,
  filterText,
  cases,
  loop,
  made,
  onClose,
  onOpen,
}) {
  const navigate = useNavigate();
  const { user } = useSafeAuthContext();
  const refresh = useRefreshLoop(projectId, topic.id);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const columns = datasetColumns(unit);
  const picked = cases.data;
  const count = picked ? picked.ids.length : null;
  const name = datasetName(topic.name, window.end, Boolean(filterText));
  const { unclear } = caseCounts(topic, lens);
  const empty = hollow(made) === "empty";
  // The message that it was built would lie over the choice on a phone.
  useEffect(() => {
    closeSnackbar(BUILT_MESSAGE);
  }, []);

  const client = useQueryClient();
  useEffect(() => {
    if (made) firstRead(client, made);
  }, [client, made]);

  const undo = useUndo({
    where: "Datasets",
    text: `${makerWords(made?.made_by, user)}This removes it from Datasets with the ${counted(made?.rows ?? 0, ROWS)} it has, also any that somebody added. If it changes before that, it stays.`,
    onDone: onClose,
    onUndo:
      made &&
      (async () => {
        // It goes whole, so first it is looked at again: what others added to
        // it is not this step's to delete. What can't be read is not deleted.
        const read = await loop.refetch();
        if (read.isError) throw read.error;
        const seen = firstRead(client, made);
        const now = read.data?.dataset ?? null;
        const kept =
          datasetKept({ seen, now, unit }) ??
          datasetKept({
            seen,
            now,
            unit,
            columns: await fetchDatasetColumns(now.id),
          });
        if (kept) {
          enqueueSnackbar(kept, {
            variant: "warning",
            autoHideDuration: VIEW_MS,
          });
          return;
        }
        await deleteDataset(made.id);
        await refresh();
        enqueueSnackbar(`Undone. “${made.name}” was removed from Datasets.`, {
          variant: "success",
        });
      }),
  });

  const confirm = async () => {
    if (!count) return;
    setBusy(true);
    setError(null);
    try {
      let there = null;
      if (empty) {
        // Rows may have come in since the page read it.
        const read = await loop.refetch();
        if (read.isError) throw new Error();
        there = read.data?.dataset ?? null;
      }
      // A topic has one dataset: the empty one makes room, any other stays.
      const kept = Boolean(there) && hollow(there) !== "empty";
      if (there && !kept) await deleteDataset(there.id);
      const built = kept
        ? { ...there, existing: true }
        : await createTopicDataset({
            projectId,
            topicId: topic.id,
            filters: filterText,
            name,
            ids: picked.ids,
            unit,
            columns,
          });
      onClose();
      // It names the sessions the dataset was built from; the rows it holds
      // (one per turn) come in after.
      enqueueSnackbar(
        built.existing
          ? "This topic already has a dataset."
          : `Dataset built: ${counted(count, units)} in “${built.name}”.`,
        {
          key: BUILT_MESSAGE,
          variant: built.existing ? "info" : "success",
          autoHideDuration: VIEW_MS,
          action: () => (
            <Button color="inherit" size="small" onClick={onOpen}>
              View dataset
            </Button>
          ),
        },
      );
    } catch (failure) {
      setError(datasetError(failure, units.many));
    } finally {
      setBusy(false);
      refresh();
    }
  };

  if (made && !empty)
    return {
      rows: [
        { label: "Name", value: made.name },
        { label: "Rows", value: rowsWords(made) },
        ...(made.filters ? [{ label: "Only where", value: made.filters }] : []),
        { label: "Columns", value: <Columns columns={columns} /> },
      ],
      children: undo.notice,
      busy: undo.busy,
      extraAction: undo.button,
      cancelLabel: "Close",
      confirmLabel: "Open in Datasets",
      onConfirm: () => navigate(datasetPath(made.id)),
    };

  return {
    loading: cases.isLoading,
    loadError: cases.isError ? "The cases couldn't be read." : null,
    onRetry: () => cases.refetch(),
    visual: count ? (
      <SplitBar
        label={counted(count, CASES)}
        fail={picked.wrong.length}
        pass={picked.right.length}
        failLabel="Wrong"
        passLabel="Right"
      />
    ) : null,
    rows: [
      { label: "Name", value: name },
      {
        label: "Cases",
        value: count ? casesWords(picked, topic, lens) : "None",
      },
      ...(filterText ? [{ label: "Only where", value: filterText }] : []),
      { label: "Columns", value: <Columns columns={columns} /> },
      // Copying stored cases reads no model.
      { label: "Credits", value: "None" },
    ],
    notice:
      picked && !count
        ? unclear
          ? `Nobody can tell how these ${units.many} ended, so there is no case to copy.`
          : `No ${units.many} of this topic in this window.`
        : empty
          ? emptyWords(made, user)
          : null,
    children: (
      <Typography variant="s1" color="text.secondary">
        {unit === "sessions"
          ? "One row for each turn: what was asked and answered, its model, cost and time. How it went and what went wrong are said of its whole session, whose other turns have the same session_id."
          : `One row for each ${units.one}: what went in and came out, how it went and what went wrong, its model, cost and time.`}
        {unclear > 0 &&
          count > 0 &&
          ` ${counted(unclear, units)} with an unclear end ${unclear === 1 ? "is" : "are"} left out.`}
      </Typography>
    ),
    error,
    busy,
    confirmLabel: busy ? "Building…" : empty ? "Build again" : "Build dataset",
    confirmTip: `It appears in Datasets as “${name}”, ready for experiments.`,
    confirmDisabled: !count,
    onConfirm: confirm,
  };
}
