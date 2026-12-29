import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { isSorting } from "./TopicFacts";
import { MergeDialog, RenameDialog, SplitDialog } from "./TopicEditDialogs";

// The topic's ⋯ menu, in the prototype's order: hand the topic over (Ask,
// an alert, a new report), then change it (rename, merge, split), then hide
// it. Changes apply at once with Undo; the page sends them (`onEdit`). Only
// people who can change the workspace see the menu.

// eslint-disable-next-line react-refresh/only-export-components
export const SPLIT_REASONS = {
  list: "Topics in this grouping come from its list",
  sorting: "Wait until this topic finishes sorting",
  hidden: "Show the topic again to split it",
  few: "Needs at least two sub-topics",
};
// eslint-disable-next-line react-refresh/only-export-components
export const ALERT_REASONS = {
  filtered: "Alerts watch the whole topic. Clear filters to create one.",
  empty: "Choose a time range with sessions to set an alert.",
};

/** Why Split is off for this topic, or null when it can be split. */
// eslint-disable-next-line react-refresh/only-export-components
export function splitReason({ topic, subtopics, listLens }) {
  if (listLens) return SPLIT_REASONS.list;
  if (isSorting(topic)) return SPLIT_REASONS.sorting;
  if (topic?.hidden) return SPLIT_REASONS.hidden;
  if ((subtopics ?? []).length < 2) return SPLIT_REASONS.few;
  return null;
}

// One menu item. A disabled one keeps its reason in a tooltip, on a span
// so the tooltip still opens. The menu's own props (focus, tab order) pass
// through to the MenuItem.
function Item({
  icon,
  label,
  onClick,
  disabled = false,
  reason,
  danger,
  children,
  ...other
}) {
  const item = (
    <MenuItem {...other} disabled={disabled} onClick={onClick}>
      <ListItemIcon sx={danger ? { color: "error.main" } : undefined}>
        <Iconify icon={icon} width={14} />
      </ListItemIcon>
      <ListItemText
        primaryTypographyProps={danger ? { color: "error.main" } : undefined}
      >
        {label}
      </ListItemText>
      {children}
    </MenuItem>
  );
  if (!disabled || !reason) return item;
  return (
    <Tooltip title={reason} arrow describeChild placement="left">
      <span>{item}</span>
    </Tooltip>
  );
}
Item.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
  reason: PropTypes.string,
  danger: PropTypes.bool,
  children: PropTypes.node,
};

export default function TopicMenu({
  projectId,
  lens,
  range,
  topic,
  alert,
  subtopics = [],
  units = "sessions",
  unitLabel,
  labels,
  listLens = false,
  filtered = false,
  busy = false,
  askDenied = false,
  onAsk,
  onReport,
  onAlert,
  onEdit,
  onRemove,
  openOnMount = false,
}) {
  const canWrite = useCanStartRuns();
  const [anchor, setAnchor] = useState(null);
  const [dialog, setDialog] = useState(null);
  // The Topics row's "Rename, merge or split…" opens this page with the
  // menu open on its changes.
  const button = useRef(null);
  useEffect(() => {
    if (openOnMount && button.current) setAnchor(button.current);
  }, [openOnMount]);
  if (!canWrite) return null;
  const choose = (action) => () => {
    setAnchor(null);
    action();
  };
  const closeDialog = () => setDialog(null);
  // Nothing to hand over from a topic with no sessions in this time range,
  // nor to set a new alert by; one that is there can be changed.
  const empty = !topic.sessions;
  const alertReason = filtered
    ? ALERT_REASONS.filtered
    : empty && !alert
      ? ALERT_REASONS.empty
      : null;
  const noSplit = splitReason({ topic, subtopics, listLens });
  const ids = [topic.id];
  return (
    <>
      <Tooltip title="More topic actions" arrow>
        <IconButton
          ref={button}
          size="small"
          aria-label="More topic actions"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ border: "1px solid", borderColor: "divider" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={14} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <Item
          icon="solar:chat-round-line-linear"
          label="Ask about it"
          disabled={busy || empty}
          onClick={choose(onAsk)}
        >
          {askDenied && <EnterpriseMark compact />}
        </Item>
        <Item
          icon={alert ? "solar:check-circle-linear" : "solar:bell-linear"}
          label={alert ? "Edit alert" : "Alert me"}
          disabled={Boolean(alertReason)}
          reason={alertReason}
          onClick={choose(onAlert)}
        />
        <Item
          icon="solar:document-text-linear"
          label="New report"
          disabled={busy || empty}
          onClick={choose(onReport)}
        />
        <Divider />
        <Item
          icon="solar:pen-linear"
          label="Rename"
          onClick={choose(() => setDialog("rename"))}
        />
        <Item
          icon="solar:layers-linear"
          label="Merge into…"
          onClick={choose(() => setDialog("merge"))}
        />
        <Item
          icon="solar:widget-linear"
          label="Split"
          disabled={Boolean(noSplit)}
          reason={noSplit}
          onClick={choose(() => setDialog("split"))}
        />
        <Divider />
        {topic.hidden ? (
          <Item
            icon="solar:eye-linear"
            label="Show topic"
            onClick={choose(() => onEdit({ op: "unhide", topic_ids: ids }))}
          />
        ) : onRemove ? (
          <Item
            icon="solar:trash-bin-minimalistic-linear"
            label="Remove topic"
            danger
            onClick={choose(onRemove)}
          />
        ) : (
          <Item
            icon="solar:eye-closed-linear"
            label="Hide topic"
            danger
            onClick={choose(() => onEdit({ op: "hide", topic_ids: ids }))}
          />
        )}
      </Menu>
      {dialog === "rename" && (
        <RenameDialog
          topic={topic}
          units={units}
          onClose={closeDialog}
          onSubmit={onEdit}
        />
      )}
      {dialog === "merge" && (
        <MergeDialog
          topic={topic}
          projectId={projectId}
          lens={lens}
          range={range}
          onClose={closeDialog}
          onSubmit={onEdit}
        />
      )}
      {dialog === "split" && (
        <SplitDialog
          topic={topic}
          subtopics={subtopics}
          units={units}
          unitLabel={unitLabel}
          labels={labels}
          onClose={closeDialog}
          onSubmit={onEdit}
        />
      )}
    </>
  );
}
TopicMenu.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  // The page's time range: the merge list reads its topics over it.
  range: PropTypes.object,
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    sessions: PropTypes.number,
    hidden: PropTypes.bool,
    sorting: PropTypes.object,
    chips: PropTypes.arrayOf(PropTypes.string),
  }).isRequired,
  // The topic's alert, if one watches it: Edit alert rather than Alert me.
  alert: PropTypes.object,
  subtopics: PropTypes.array,
  units: PropTypes.string,
  unitLabel: PropTypes.object,
  labels: PropTypes.object,
  // A grouping whose topics come from its list can't be split.
  listLens: PropTypes.bool,
  // Filters are on: alerts watch the whole topic, so none is set here.
  filtered: PropTypes.bool,
  busy: PropTypes.bool,
  askDenied: PropTypes.bool,
  onAsk: PropTypes.func.isRequired,
  onReport: PropTypes.func.isRequired,
  onAlert: PropTypes.func.isRequired,
  // Sends a change: `onEdit(body, extra)` resolves truthy once saved.
  onEdit: PropTypes.func.isRequired,
  // An added topic nothing could be sorted into: Remove topic in place of
  // Hide topic.
  onRemove: PropTypes.func,
  // Opens the menu once the page has drawn it.
  openOnMount: PropTypes.bool,
};
