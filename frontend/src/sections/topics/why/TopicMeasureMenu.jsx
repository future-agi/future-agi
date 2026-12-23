import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { SelectText } from "./CompareMenu";
import { MEASURE_MENU_TITLE } from "./MeasureMenu";
import MenuSearch from "./MenuSearch";
import { askMeasureRequest, useAskMeasures } from "./askMeasures";
import {
  ASK_ANSWER,
  menuMatch,
  metricLabel,
  topicExplanationRequest,
  topicMeasureName,
  topicMeasureOptions,
} from "./whyApi";
import { subjectHint } from "./whyList";
import { useStartAndOpen, useTopicMeasureCatalog } from "./whyTopics";

// A topic's Measure: explain another number of the same topic over the
// same days. The lens's measures are read from Topics only while the menu
// is open, grouped and named as Topics names them for the project; the
// button names the number explained now, "Measure Escalation rate".

const isText = (value) => typeof value === "string" && value.trim() !== "";

// The catalog's group of built-in numbers, headed as the design's menu
// heads them.
const BUILT_IN = "builtin";
const MEASURES_GROUP = "Measures";

/**
 * The number a topic's explanation explains, as its Measure names it: the
 * measure by its own name ("Escalation rate"), the topic being Scope's.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function topicMeasureValue(explanation) {
  return (
    topicMeasureName(explanation?.request) ||
    metricLabel(explanation) ||
    "This number"
  );
}

function TopicMeasureList({
  anchorEl,
  projectId,
  explanation,
  onClose,
  onPick,
}) {
  const [query, setQuery] = useState("");
  const metric = explanation.request?.metric ?? {};
  const catalog = useTopicMeasureCatalog(projectId, metric.lens);
  const ask = useAskMeasures(projectId);
  const questions = ask.measures.filter((option) =>
    menuMatch(option.label, query),
  );
  const options = topicMeasureOptions(catalog.data, {
    report: isText(metric.run_id),
  });
  // The search filters the measures; a group with none left shows no
  // subheader.
  const matched = options.filter((option) => menuMatch(option.label, query));
  // One subheader per catalog group, as Topics' own Measure menu has.
  const items = [];
  let group = null;
  matched.forEach((option) => {
    if (option.group !== group) {
      group = option.group;
      if (group) {
        items.push(
          <ListSubheader
            key={`group-${option.groupId || group}`}
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            {/* The design heads the built-in numbers "Measures". */}
            {option.groupId === BUILT_IN ? MEASURES_GROUP : group}
          </ListSubheader>,
        );
      }
    }
    items.push(
      <MenuItem
        key={option.id}
        selected={option.id === metric.id}
        onClick={() => onPick(option)}
      >
        <Typography variant="s1" noWrap>
          {option.label}
        </Typography>
      </MenuItem>,
    );
  });
  return (
    <Menu
      open
      anchorEl={anchorEl}
      onClose={onClose}
      // The search box takes the focus; the arrow keys reach the items.
      autoFocus={false}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": MEASURE_MENU_TITLE }}
    >
      <MenuSearch value={query} onChange={setQuery} label="Search numbers..." />
      {catalog.isPending && <MenuItem disabled>Loading measures</MenuItem>}
      {catalog.isError && (
        <MenuItem disabled>Couldn&apos;t load measures</MenuItem>
      )}
      {catalog.isSuccess && options.length === 0 && (
        <MenuItem disabled>No measures to explain</MenuItem>
      )}
      {query && options.length > 0 && matched.length === 0 && (
        <MenuItem disabled>No measures match</MenuItem>
      )}
      {items}
      {/* Evals, even with none: why there is nothing to pick. */}
      {catalog.isSuccess &&
        !query &&
        !isText(metric.run_id) &&
        !options.some((option) => option.groupId === "evals") && [
          <ListSubheader
            key="evals-group"
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            Evals
          </ListSubheader>,
          <MenuItem
            key="evals-none"
            disabled
            data-testid="why-measure-no-evals"
          >
            <Typography variant="s1">No evals score this topic yet</Typography>
          </MenuItem>,
        ]}
      {/* The project's recent Ask questions, explained over these days. */}
      {questions.length > 0 && (
        <ListSubheader
          sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
        >
          Ask questions
        </ListSubheader>
      )}
      {questions.map((option) => (
        <MenuItem
          key={option.id}
          data-testid="why-measure-ask"
          onClick={() => onPick(option)}
        >
          <Typography variant="s1" noWrap>
            {option.label}
          </Typography>
        </MenuItem>
      ))}
    </Menu>
  );
}

TopicMeasureList.propTypes = {
  anchorEl: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  explanation: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
};

export default function TopicMeasureMenu({
  explanation,
  projectId,
  busy,
  setBusy,
}) {
  const canRun = useCanStartRuns();
  const [anchorEl, setAnchorEl] = useState(null);
  const { start, refusal } = useStartAndOpen({ projectId, busy, setBusy });
  const close = () => setAnchorEl(null);
  const metric = explanation.request?.metric ?? {};

  const pick = (option) => {
    close();
    // One start at a time, Scope's and Compare's included.
    if (busy || option.id === metric.id) return;
    if (option.type === ASK_ANSWER) {
      // An Ask question's answer, over the same days: a number of the
      // project, not of this topic.
      start(askMeasureRequest(explanation, option), {
        topic: false,
        name: option.label,
        lens: null,
      });
      return;
    }
    start(
      topicExplanationRequest(explanation, { measureId: option.id }),
      subjectHint(explanation),
    );
  };

  // The measure by its own name: the topic is Scope's.
  const label = topicMeasureValue(explanation);
  return (
    <>
      <Tooltip
        title={canRun ? MEASURE_MENU_TITLE : VIEWER_CANT_RUN}
        describeChild
      >
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box
          component="span"
          tabIndex={canRun ? undefined : 0}
          sx={{ maxWidth: "100%" }}
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canRun || busy}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchorEl)}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
            data-testid="why-scope-measure"
            sx={{ maxWidth: "100%" }}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            <SelectText label="Measure" value={label} />
          </Button>
        </Box>
      </Tooltip>
      {refusal && (
        <Typography
          variant="s3"
          role="alert"
          data-testid="why-measure-refusal"
          sx={{ color: "status.danger.fg" }}
        >
          {refusal}
        </Typography>
      )}
      {anchorEl && (
        <TopicMeasureList
          anchorEl={anchorEl}
          projectId={projectId}
          explanation={explanation}
          onClose={close}
          onPick={pick}
        />
      )}
    </>
  );
}

TopicMeasureMenu.propTypes = {
  /** The saved topic explanation whose topic and days the new one keeps. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Whether a start from Measure, Scope or Compare is still answering. */
  busy: PropTypes.bool.isRequired,
  setBusy: PropTypes.func.isRequired,
};
