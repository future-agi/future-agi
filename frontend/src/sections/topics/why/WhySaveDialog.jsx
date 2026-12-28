import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  ListSubheader,
  MenuItem,
  Stack,
  TextField,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router-dom";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useTopicsConfig } from "src/sections/topics/explore/api/configApi";
import { topicWhyBody } from "./TopicWhyButton";
import { topicMeasureOptions } from "./whyApi";
import {
  DEFAULT_WINDOW_DAYS,
  START_METRICS,
  START_WINDOWS,
  startBody,
  startExplanation,
  startWindow,
  subjectHint,
  whyListKeys,
} from "./whyList";
import {
  lensTopics,
  useLensesTopics,
  useTopicMeasureCatalog,
} from "./whyTopics";

// "Explain a number": starts a new change explanation on a measure and a
// window, then the server works out why it changed and keeps the answer.
// The page it opens on shows the run's progress. With Topics on, Scope
// picks the whole project or one topic of a lens, and a topic is explained
// on its lens's own measures, in the project's words. A report sample's
// topics are not offered: their days are the report's.

const START_FAILED = "The explanation could not be started.";
// The Topics states whose topics can be explained.
const TOPICS_ON = ["live", "paused_credits"];
const WHOLE_PROJECT = "project";

const isText = (value) => typeof value === "string" && value.trim() !== "";
const listOf = (value) => (Array.isArray(value) ? value : []);
// A lens the live overview reads: switched on, and not the map-only lens
// (What the AI did), which the overview refuses.
const isLens = (lens) =>
  isText(lens?.id) &&
  isText(lens?.name) &&
  lens.enabled !== false &&
  !lens.map_only;

// A topic's value in the Scope list: its lens and its id.
const topicValue = (lens, topicId) => `topic:${lens}:${topicId}`;

function topicOf(value) {
  if (value === WHOLE_PROJECT) return null;
  const [, lens, ...rest] = value.split(":");
  return { lens, topicId: rest.join(":") };
}

// One lens in the Scope list: its name, then its topics, or a placeholder
// while they load. MenuItems the select holds itself, not a component.
function lensItems(lens, read) {
  const items = [
    <ListSubheader
      key={`lens-${lens.id}`}
      sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
    >
      {lens.name}
    </ListSubheader>,
  ];
  if (!read || read.isPending) {
    items.push(
      <MenuItem key={`loading-${lens.id}`} disabled>
        Loading topics
      </MenuItem>,
    );
  } else if (read.isError) {
    items.push(
      <MenuItem key={`error-${lens.id}`} disabled>
        Couldn&apos;t load topics
      </MenuItem>,
    );
  }
  lensTopics(read?.data).forEach((topic) => {
    const value = topicValue(lens.id, topic.id);
    items.push(
      <MenuItem key={value} value={value}>
        {topic.name}
      </MenuItem>,
    );
  });
  return items;
}

export default function WhySaveDialog({ open, projectId, onClose }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [scope, setScope] = useState(WHOLE_PROJECT);
  const [metricId, setMetricId] = useState(START_METRICS[0].id);
  const [measureId, setMeasureId] = useState(null);
  const [days, setDays] = useState(DEFAULT_WINDOW_DAYS);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // The Scope list has been opened: from then on its topics are read.
  const [listed, setListed] = useState(false);

  // Topics' settings are read only while the dialog is open.
  const config = useTopicsConfig(open ? projectId : undefined);
  const topicsOn = TOPICS_ON.includes(config.data?.status);
  const lenses = topicsOn ? listOf(config.data?.lenses).filter(isLens) : [];
  const window = startWindow({ days });
  const reads = useLensesTopics(
    projectId,
    lenses.map((lens) => lens.id),
    window,
    { enabled: open && listed },
  );
  const topic = topicsOn ? topicOf(scope) : null;
  const catalog = useTopicMeasureCatalog(projectId, topic?.lens, {
    enabled: open && Boolean(topic),
  });
  const measures = topicMeasureOptions(catalog.data);
  // The lens's own default measure until another is picked.
  const fallback =
    measures.find((item) => item.id === catalog.data?.default)?.id ??
    measures[0]?.id ??
    null;
  const measure = measures.some((item) => item.id === measureId)
    ? measureId
    : fallback;

  const close = () => {
    if (busy) return;
    setError("");
    onClose();
  };

  const bodyFor = () => {
    if (!topic) return startBody({ projectId, metricId, days });
    return topicWhyBody({
      projectId,
      topicId: topic.topicId,
      lens: topic.lens,
      measure,
      start: window.start,
      end: window.end,
    });
  };

  // What the page it opens names while it loads, in the words it names it
  // by once read, so its crumb does not change: the list's words, but a
  // latency as the page writes it ("Latency (typical)").
  const subjectFor = () => {
    if (!topic) {
      const metric = START_METRICS.find((item) => item.id === metricId);
      return subjectHint({
        metric: { type: "system_metric", id: metricId },
        label: metric?.label ?? "",
      });
    }
    const index = lenses.findIndex((lens) => lens.id === topic.lens);
    const named = lensTopics(reads[index]?.data).find(
      (item) => item.id === topic.topicId,
    );
    return { topic: true, name: named?.name ?? "", lens: topic.lens };
  };

  const submit = async () => {
    if (busy || !projectId) return;
    const body = bodyFor();
    if (!body) {
      setError(START_FAILED);
      return;
    }
    setBusy(true);
    setError("");
    try {
      const created = await startExplanation(body);
      queryClient.invalidateQueries({ queryKey: whyListKeys.list(projectId) });
      if (!created) {
        setBusy(false);
        setError(START_FAILED);
        return;
      }
      // The run has only started; the page it opens shows its progress.
      enqueueSnackbar("Explanation started", { variant: "success" });
      setBusy(false);
      onClose();
      // Opened from the project's changes, which its first crumb goes back
      // to.
      navigate(paths.dashboard.insightsHub.why(projectId, created.id), {
        state: { from: "weekly-changes", subject: subjectFor() },
      });
    } catch (failure) {
      setBusy(false);
      setError(actionErrorMessage(failure, { fallback: START_FAILED }));
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={close}
      onSubmit={submit}
      title="Explain a number"
      actionBtnTitle="Start"
      isValid={Boolean(projectId) && (!topic || Boolean(measure))}
      isLoading={busy}
      modalWidth="420px"
    >
      <Stack spacing={2}>
        {lenses.length > 0 && (
          <TextField
            select
            size="small"
            label="Scope"
            value={scope}
            onChange={(event) => {
              setScope(event.target.value);
              setMeasureId(null);
            }}
            SelectProps={{ onOpen: () => setListed(true) }}
            disabled={busy}
            fullWidth
          >
            <MenuItem value={WHOLE_PROJECT}>Whole project</MenuItem>
            {lenses.flatMap((lens, index) => lensItems(lens, reads[index]))}
          </TextField>
        )}
        {topic ? (
          <TextField
            select
            size="small"
            label="Measure"
            value={measure ?? ""}
            onChange={(event) => setMeasureId(event.target.value)}
            disabled={busy || measures.length === 0}
            fullWidth
          >
            {measures.map((item) => (
              <MenuItem key={item.id} value={item.id}>
                {item.label}
              </MenuItem>
            ))}
          </TextField>
        ) : (
          <TextField
            select
            size="small"
            label="Measure"
            value={metricId}
            onChange={(event) => setMetricId(event.target.value)}
            disabled={busy}
            fullWidth
          >
            {START_METRICS.map((metric) => (
              <MenuItem key={metric.id} value={metric.id}>
                {metric.label}
              </MenuItem>
            ))}
          </TextField>
        )}
        <TextField
          select
          size="small"
          label="Window"
          value={days}
          onChange={(event) => setDays(Number(event.target.value))}
          disabled={busy}
          fullWidth
        >
          {START_WINDOWS.map((option) => (
            <MenuItem key={option.days} value={option.days}>
              {option.label}
            </MenuItem>
          ))}
        </TextField>
        {error && (
          <Alert severity="error" data-testid="why-save-error">
            {error}
          </Alert>
        )}
      </Stack>
    </ModalWrapper>
  );
}

WhySaveDialog.propTypes = {
  open: PropTypes.bool,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};
