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
import {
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

/**
 * The number a topic's explanation explains, as its Measure names it: the
 * measure by its own name ("Escalation rate"), the topic being Scope's.
 */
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
  const metric = explanation.request?.metric ?? {};
  const catalog = useTopicMeasureCatalog(projectId, metric.lens);
  const options = topicMeasureOptions(catalog.data, {
    report: isText(metric.run_id),
  });
  // One subheader per catalog group, as Topics' own Measure menu has.
  const items = [];
  let group = null;
  options.forEach((option) => {
    if (option.group !== group) {
      group = option.group;
      if (group) {
        items.push(
          <ListSubheader key={`group-${option.groupId || group}`}>
            {group}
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
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": MEASURE_MENU_TITLE }}
    >
      {catalog.isPending && <MenuItem disabled>Loading measures</MenuItem>}
      {catalog.isError && (
        <MenuItem disabled>Couldn&apos;t load measures</MenuItem>
      )}
      {catalog.isSuccess && options.length === 0 && (
        <MenuItem disabled>No measures to explain</MenuItem>
      )}
      {items}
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
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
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
