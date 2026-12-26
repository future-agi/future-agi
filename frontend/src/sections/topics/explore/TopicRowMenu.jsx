import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { featureRequest } from "./live/liveModel";
import { isUnsorted } from "./topic/topicChips";

// A topic row's ⋯ menu on the Topics overview. It sits beside the row's
// link, never inside it, so opening it never opens the topic. It shows on
// the row's hover or keyboard focus, and always where there is no hover.

// eslint-disable-next-line react-refresh/only-export-components
export const ROW_MENU_CLASS = "topic-row-menu";

export default function TopicRowMenu({
  topic,
  busy,
  askDenied,
  onOpen,
  onExplain,
  onCheck,
  onReport,
  unitsWord = "sessions",
  live = false,
  whyOn = true,
  onToggle,
  sessionsLink,
  listName = "Sessions",
  onEdit,
  onHide,
}) {
  const canWrite = useCanStartRuns();
  const [anchor, setAnchor] = useState(null);
  // Tells the row when the menu opens and closes, so it can stay marked.
  const show = (element) => {
    setAnchor(element);
    onToggle?.(Boolean(element));
  };
  const close = () => show(null);
  const choose = (action) => () => {
    close();
    action(topic);
  };
  // Nothing to hand over from a topic with no sessions.
  const empty = !topic.sessions;
  // A topic still sorting opens its list anyway: the list says it is
  // "Sorting into <topic>…" and fills in as sessions are sorted.
  const sorting =
    Boolean(topic.sorting) || (topic.chips ?? []).includes("sorting");
  // An added topic that finished sorting with nothing in it.
  const unsorted = isUnsorted(topic);
  // A topic users ask for that the agent has no tool for: its row copies a
  // feature request (overview.js:1290), as its card and Fix first row do.
  const noTool =
    live &&
    ((topic.chips ?? []).includes("no_tool") ||
      topic.action?.id === "copy_request");
  const copyRequest = async () => {
    close();
    const copied = await copyToClipboard(featureRequest(topic));
    enqueueSnackbar(
      copied
        ? `Copied a feature request for ${topic.name}`
        : "Could not copy the feature request.",
      { variant: copied ? "success" : "error" },
    );
  };
  // A row that stays marked while its menu is open (it passes onToggle) gets
  // the menu to the left of the ⋯, centred on that row, rather than dropping
  // over the rows below. Any other row keeps the menu below the ⋯, clear of
  // the row's own values.
  const marked = Boolean(onToggle);
  const placement = marked
    ? {
        anchorOrigin: { vertical: "center", horizontal: "left" },
        transformOrigin: { vertical: "center", horizontal: "right" },
      }
    : {
        anchorOrigin: { vertical: "bottom", horizontal: "right" },
        transformOrigin: { vertical: "top", horizontal: "right" },
      };
  // What the menu opens beside. The ⋯ sits in its own cell beside the row's
  // link, and the value column (the rate and its change) is right next to
  // it, so a menu beside the ⋯ covers the rates of this row and the rows
  // around it. On a marked live row with a bar, the menu opens left of the
  // row's value cell instead, over the free end of the bar column, and every
  // rate stays in view. Other rows keep it beside the ⋯.
  const anchorFor = (button) => {
    if (!marked || !live) return button;
    const row = button.parentElement?.parentElement;
    return row?.querySelector(".topic-bar")?.nextElementSibling ?? button;
  };
  // The surrounding row already opens the topic for read-only members.
  if (!canWrite) return null;
  const sessionsTo = sessionsLink?.(topic) ?? null;
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          size="small"
          className={ROW_MENU_CLASS}
          aria-label={`${topic.name} actions`}
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => show(anchorFor(event.currentTarget))}
          sx={{
            opacity: 0,
            "&:focus-visible, &[aria-expanded='true']": { opacity: 1 },
            "@media (hover: none)": { opacity: 1 },
          }}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        {...placement}
      >
        <MenuItem onClick={choose(onOpen)}>
          <ListItemIcon>
            <Iconify icon="solar:arrow-right-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Open topic</ListItemText>
        </MenuItem>
        {/* Its sessions in Sessions (Trace for traces), filtered to it. */}
        {sessionsTo && (
          <MenuItem
            component={RouterLink}
            to={sessionsTo}
            disabled={empty && !sorting}
            onClick={close}
          >
            <ListItemIcon>
              <Iconify icon="solar:list-check-linear" width={14} />
            </ListItemIcon>
            <ListItemText>
              Open its {unitsWord} in {listName}
            </ListItemText>
          </MenuItem>
        )}
        {whyOn && (
          <MenuItem disabled={busy || empty} onClick={choose(onExplain)}>
            <ListItemIcon>
              <Iconify icon="solar:document-text-linear" width={14} />
            </ListItemIcon>
            <ListItemText>
              {live ? "Explain change" : "Explain in Insights"}
            </ListItemText>
          </MenuItem>
        )}
        {/* A live row hands its sessions to a new report, as the design's
            row menu does. */}
        {live && onReport && (
          <MenuItem disabled={busy || empty} onClick={choose(onReport)}>
            <ListItemIcon>
              <Iconify icon="solar:stars-minimalistic-linear" width={14} />
            </ListItemIcon>
            <ListItemText secondary={`New report on these ${unitsWord}`}>
              Explain in Insights
            </ListItemText>
          </MenuItem>
        )}
        <MenuItem disabled={busy || empty} onClick={choose(onCheck)}>
          <ListItemIcon>
            <Iconify icon="solar:chat-round-line-linear" width={14} />
          </ListItemIcon>
          <ListItemText>
            {live ? "Fix plan" : "Check every session"}
          </ListItemText>
          {askDenied && <EnterpriseMark compact />}
        </MenuItem>
        {noTool && (
          <MenuItem disabled={empty} onClick={copyRequest}>
            <ListItemIcon>
              <Iconify icon="solar:copy-linear" width={14} />
            </ListItemIcon>
            <ListItemText>Copy feature request</ListItemText>
          </MenuItem>
        )}
        {/* Live rows open Edit topics, where the row's own controls
            rename, merge, split or hide it; Hide topic hides it at once. */}
        {(onEdit || onHide) && <Divider />}
        {onEdit && (
          <MenuItem onClick={choose(onEdit)}>
            <ListItemIcon>
              <Iconify icon="solar:pen-2-linear" width={14} />
            </ListItemIcon>
            <ListItemText>Rename, merge or split…</ListItemText>
          </MenuItem>
        )}
        {/* An added topic nothing could be sorted into is removed, as its
            page's Remove topic does, not hidden. */}
        {onHide && (
          <MenuItem onClick={choose(onHide)}>
            <ListItemIcon>
              <Iconify
                icon={
                  unsorted
                    ? "solar:trash-bin-minimalistic-linear"
                    : "solar:eye-closed-linear"
                }
                width={14}
              />
            </ListItemIcon>
            <ListItemText>
              {unsorted ? "Remove topic" : "Hide topic"}
            </ListItemText>
          </MenuItem>
        )}
      </Menu>
    </>
  );
}

TopicRowMenu.propTypes = {
  live: PropTypes.bool,
  whyOn: PropTypes.bool,
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    sessions: PropTypes.number,
    // A live row's chips ("no_tool") and its change card's action.
    chips: PropTypes.arrayOf(PropTypes.string),
    action: PropTypes.shape({ id: PropTypes.string }),
    // Still sorting its last 30 days: {done, total, pct}.
    sorting: PropTypes.oneOfType([PropTypes.object, PropTypes.bool]),
  }).isRequired,
  busy: PropTypes.bool,
  // Instant eval is Enterprise: Check every session is marked without it.
  askDenied: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onExplain: PropTypes.func.isRequired,
  onCheck: PropTypes.func.isRequired,
  // A live row's Explain in Insights: a new report on the topic's sessions.
  onReport: PropTypes.func,
  // What the project's units are called ("sessions", "calls").
  unitsWord: PropTypes.string,
  // Called with true when the menu opens and false when it closes.
  onToggle: PropTypes.func,
  // The topic's sessions in Sessions (or Trace): topic → address or null.
  sessionsLink: PropTypes.func,
  // "Sessions", or "Trace" for a project read by traces.
  listName: PropTypes.string,
  // A live row's Rename, merge or split…: the list in Edit topics.
  onEdit: PropTypes.func,
  // Hides the topic, with an Undo.
  onHide: PropTypes.func,
};
