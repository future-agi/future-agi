import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  List,
  ListItemButton,
  ListItemText,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useLiveRead } from "../live/liveApi";
import { compactCount } from "../live/liveModel";
import OutcomeBar from "../OutcomeBars";

// The dialogs behind the topic's ⋯ menu: Rename, Merge into… and Split.
// Each sends one change through `onSubmit(body, extra)`, which resolves
// truthy once the change is saved; the dialog then closes. A failed change
// keeps the dialog open (the page says why).

const MAX_NAME = 255;
const MIN_PARTS = 2;
const MAX_PARTS = 6;
const tabular = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

// A submit that stays pending until the change answers, and closes on
// success.
function useSubmit(onSubmit, onClose) {
  const [pending, setPending] = useState(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const submit = async (body, extra = {}) => {
    if (pending) return;
    setPending(true);
    try {
      const done = await onSubmit(body, extra);
      if (done && mounted.current) onClose();
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  const close = () => {
    if (!pending) onClose();
  };
  return { pending, submit, close };
}

/** Rename: one name, prefilled; the sessions stay where they are. */
export function RenameDialog({ topic, units = "sessions", onClose, onSubmit }) {
  const [name, setName] = useState(topic.name ?? "");
  const { pending, submit, close } = useSubmit(onSubmit, onClose);
  const trimmed = name.trim();
  const disabled = pending || !trimmed || trimmed === topic.name;
  const save = () => {
    if (disabled) return;
    submit({ op: "rename", topic_ids: [topic.id], name: trimmed });
  };
  return (
    <ClosableDialog
      open
      onClose={close}
      aria-labelledby="topic-rename-title"
      fullWidth
      maxWidth="xs"
    >
      <DialogTitle id="topic-rename-title">Rename topic</DialogTitle>
      <DialogContent>
        <Stack spacing={2} pt={0.5}>
          <TextField
            label="Name"
            size="small"
            value={name}
            autoFocus
            inputProps={{ maxLength: MAX_NAME }}
            onChange={(event) => setName(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") save();
            }}
            helperText={`Renamed in Insights and in its alerts. An eval or a dataset made from it keeps its own name. ${formatCount(topic.sessions ?? 0)} ${units} stay put.`}
          />
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button color="inherit" disabled={pending} onClick={close}>
          Cancel
        </Button>
        <Button variant="contained" disabled={disabled} onClick={save}>
          {pending ? "Renaming…" : "Rename"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
RenameDialog.propTypes = {
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    sessions: PropTypes.number,
  }).isRequired,
  units: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onSubmit: PropTypes.func.isRequired,
};

// The lens's other top-level topics, read only while the dialog is open.
function MergeTargets({
  projectId,
  lens,
  range,
  topicId,
  search,
  onPick,
  pending,
}) {
  const query = useLiveRead(
    "overview",
    { project_id: projectId, lens, start: range?.start, end: range?.end },
    true,
  );
  if (query.isError)
    return (
      <Alert
        severity="error"
        action={
          <Button color="inherit" size="small" onClick={() => query.refetch()}>
            Retry
          </Button>
        }
      >
        Could not load this grouping’s topics.
      </Alert>
    );
  if (query.isLoading)
    return (
      <Stack spacing={1} aria-busy="true">
        <Skeleton variant="rounded" height={32} />
        <Skeleton variant="rounded" height={32} />
        <Skeleton variant="rounded" height={32} />
      </Stack>
    );
  const words = search.trim().toLowerCase();
  const targets = (query.data?.topics ?? []).filter(
    (item) =>
      item?.id &&
      item.id !== topicId &&
      !item.parent_id &&
      (!words ||
        String(item.name ?? "")
          .toLowerCase()
          .includes(words)),
  );
  if (!targets.length)
    return (
      <Typography variant="s1" color="text.secondary">
        {words ? "No topics match" : "No other topics in this grouping"}
      </Typography>
    );
  return (
    <List
      dense
      disablePadding
      aria-label="Topics to merge into"
      sx={{ maxHeight: 320, overflowY: "auto" }}
    >
      {targets.map((item) => (
        <ListItemButton
          key={item.id}
          disabled={pending}
          onClick={() => onPick(item)}
          sx={{ borderRadius: 1, gap: 1 }}
        >
          <ListItemText
            primary={item.name}
            primaryTypographyProps={{ noWrap: true, title: item.name }}
          />
          <Typography variant="s1" color="text.secondary" sx={tabular}>
            {compactCount(item.sessions)}
          </Typography>
        </ListItemButton>
      ))}
    </List>
  );
}
MergeTargets.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  range: PropTypes.object,
  topicId: PropTypes.string.isRequired,
  search: PropTypes.string.isRequired,
  onPick: PropTypes.func.isRequired,
  pending: PropTypes.bool,
};

/**
 * Merge into…: a searchable list of the lens's other top-level topics with
 * their counts. A click merges; `extra.target` is the topic picked.
 */
export function MergeDialog({
  topic,
  projectId,
  lens,
  range,
  onClose,
  onSubmit,
}) {
  const [search, setSearch] = useState("");
  const { pending, submit, close } = useSubmit(onSubmit, onClose);
  return (
    <ClosableDialog
      open
      onClose={close}
      aria-labelledby="topic-merge-title"
      fullWidth
      maxWidth="xs"
    >
      <DialogTitle id="topic-merge-title" sx={{ overflowWrap: "anywhere" }}>
        {`Merge "${topic.name}" into…`}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.5} pt={0.5}>
          <TextField
            label="Search topics"
            size="small"
            value={search}
            autoFocus
            onChange={(event) => setSearch(event.target.value)}
          />
          <MergeTargets
            projectId={projectId}
            lens={lens}
            range={range}
            topicId={topic.id}
            search={search}
            pending={pending}
            onPick={(target) =>
              submit(
                { op: "merge", topic_ids: [topic.id], into: target.id },
                { target },
              )
            }
          />
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button color="inherit" disabled={pending} onClick={close}>
          Cancel
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
MergeDialog.propTypes = {
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
  }).isRequired,
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  range: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onSubmit: PropTypes.func.isRequired,
};

/**
 * Split: the topic's sub-topics, each with its count and outcome bar; the
 * first six are picked. "Split into N" takes 2 to 6; each part is seeded
 * from its sub-topic.
 */
export function SplitDialog({
  topic,
  subtopics = [],
  units = "sessions",
  unitLabel,
  labels,
  onClose,
  onSubmit,
}) {
  const [picked, setPicked] = useState(
    () => new Set(subtopics.slice(0, MAX_PARTS).map((sub) => sub.id)),
  );
  const { pending, submit, close } = useSubmit(onSubmit, onClose);
  const parts = subtopics.filter((sub) => picked.has(sub.id));
  const fits = parts.length >= MIN_PARTS && parts.length <= MAX_PARTS;
  const max = Math.max(1, ...subtopics.map((sub) => sub.sessions || 0));
  const toggle = (id) => {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };
  const save = () => {
    if (!fits || pending) return;
    submit(
      {
        op: "split",
        topic_ids: [topic.id],
        parts: parts.map((sub) => ({ name: sub.name, sub_topic_id: sub.id })),
      },
      { count: parts.length },
    );
  };
  return (
    <ClosableDialog
      open
      onClose={close}
      aria-labelledby="topic-split-title"
      fullWidth
      maxWidth="sm"
    >
      <DialogTitle id="topic-split-title" sx={{ overflowWrap: "anywhere" }}>
        {`Split "${topic.name}"`}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1} pt={0.5}>
          <Typography variant="s1" color="text.secondary">
            From its sub-topics
          </Typography>
          {subtopics.map((sub) => (
            <Box
              key={sub.id}
              sx={{
                display: "grid",
                gridTemplateColumns: "minmax(0,1fr) auto minmax(80px,140px)",
                alignItems: "center",
                gap: 1.5,
              }}
            >
              <FormControlLabel
                sx={{ minWidth: 0, mr: 0 }}
                control={
                  <Checkbox
                    size="small"
                    checked={picked.has(sub.id)}
                    disabled={pending}
                    onChange={() => toggle(sub.id)}
                  />
                }
                label={
                  <Typography variant="s1" noWrap title={sub.name}>
                    {sub.name}
                  </Typography>
                }
              />
              <Typography variant="s1" color="text.secondary" sx={tabular}>
                {formatCount(sub.sessions)} {units}
              </Typography>
              <Box sx={{ minWidth: 0 }}>
                <OutcomeBar
                  topic={sub}
                  max={max}
                  labels={labels}
                  units={unitLabel}
                />
              </Box>
            </Box>
          ))}
          <Typography variant="s1" color="text.secondary">
            {fits
              ? `${parts.length} new topics. They sort the last 30 days; “${topic.name}” stays until they finish.`
              : `Pick ${MIN_PARTS} to ${MAX_PARTS} sub-topics.`}
          </Typography>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button color="inherit" disabled={pending} onClick={close}>
          Cancel
        </Button>
        <Button variant="contained" disabled={!fits || pending} onClick={save}>
          {pending ? "Splitting…" : `Split into ${parts.length}`}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
SplitDialog.propTypes = {
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
  }).isRequired,
  subtopics: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      name: PropTypes.string,
      sessions: PropTypes.number,
      outcomes: PropTypes.object,
    }),
  ),
  units: PropTypes.string,
  // {one, many}: the project's unit words, for the outcome bars.
  unitLabel: PropTypes.object,
  // The outcomes in the project's words, by bucket.
  labels: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onSubmit: PropTypes.func.isRequired,
};
