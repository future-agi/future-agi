import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { SelectText } from "./CompareMenu";
import MenuSearch from "./MenuSearch";
import { menuMatch, topicExplanationRequest } from "./whyApi";
import {
  lensTopics,
  topicScopeText,
  useLensName,
  useLensTopics,
  useStartAndOpen,
} from "./whyTopics";

// A topic's Scope: explain the same number for another topic of the same
// lens, over the same days. The lens's topics are read from Topics as the
// page opens, for someone who can start one, so the menu lists them at
// once. A topic measure exists only per topic, so there is no "All topics":
// the menu says so.

export const SCOPE_MENU_TITLE = "Explain another topic";
// A topic's number is read over its own sessions only.
const PER_TOPIC = "This number is read per topic, so pick one.";

const isText = (value) => typeof value === "string" && value.trim() !== "";

/** The topic a topic's explanation is about, as its Scope names it. */
export function topicScopeValue(explanation) {
  const name = explanation?.request?.metric?.name;
  return isText(name) ? name : "Topic";
}

function TopicList({ anchorEl, projectId, explanation, onClose, onPick }) {
  const [query, setQuery] = useState("");
  const metric = explanation.request?.metric ?? {};
  const topics = useLensTopics(projectId, explanation);
  const lens = useLensName(projectId, metric.lens);
  const all = lensTopics(topics.data);
  // The search filters the lens's topics by name.
  const rows = all.filter((row) => menuMatch(row.name, query));
  return (
    <Menu
      open
      anchorEl={anchorEl}
      onClose={onClose}
      // The search box takes the focus; the arrow keys reach the topics.
      autoFocus={false}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": SCOPE_MENU_TITLE }}
    >
      <MenuSearch value={query} onChange={setQuery} label="Search topics..." />
      <ListSubheader>{lens.name || "Topics"}</ListSubheader>
      {topics.isPending && <MenuItem disabled>Loading topics</MenuItem>}
      {topics.isError && (
        <MenuItem disabled>Couldn&apos;t load topics</MenuItem>
      )}
      {topics.isSuccess && all.length === 0 && (
        <MenuItem disabled>No topics in this lens</MenuItem>
      )}
      {query && all.length > 0 && rows.length === 0 && (
        <MenuItem disabled>No topics match</MenuItem>
      )}
      {rows.map((row) => (
        <MenuItem
          key={row.id}
          selected={row.id === metric.topic_id}
          onClick={() => onPick(row)}
        >
          <ListItemText
            primary={row.name}
            secondary={row.sessions === null ? null : formatCount(row.sessions)}
            primaryTypographyProps={{ variant: "s1", noWrap: true }}
            secondaryTypographyProps={{ variant: "s3" }}
          />
        </MenuItem>
      ))}
      {/* Why there is no choice across every topic: a note, not an item. */}
      <ListSubheader
        disableSticky
        data-testid="why-scope-per-topic"
        sx={{ typography: "s3", lineHeight: 1.5, py: 0.75 }}
      >
        {PER_TOPIC}
      </ListSubheader>
    </Menu>
  );
}

TopicList.propTypes = {
  anchorEl: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  explanation: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
};

export default function TopicScopeMenu({
  explanation,
  projectId,
  busy,
  setBusy,
}) {
  const canRun = useCanStartRuns();
  const [anchorEl, setAnchorEl] = useState(null);
  const { start, refusal } = useStartAndOpen({ projectId, busy, setBusy });
  // The lens's topics are read as the page opens, for someone who can pick
  // one, so the menu lists them at once: a cold read of them can take
  // seconds. The open menu reads the same query from the cache.
  useLensTopics(projectId, explanation, { enabled: canRun });
  const close = () => setAnchorEl(null);
  const metric = explanation.request?.metric ?? {};
  const name = topicScopeValue(explanation);

  const pick = (row) => {
    close();
    // One start at a time, Measure's and Compare's included.
    if (busy || row.id === metric.topic_id) return;
    start(topicExplanationRequest(explanation, { topicId: row.id }), {
      topic: true,
      name: row.name,
      lens: metric.lens ?? null,
    });
  };

  return (
    <>
      <Tooltip
        title={canRun ? topicScopeText(explanation) : VIEWER_CANT_RUN}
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
            data-testid="why-scope-scope"
            sx={{ maxWidth: "100%" }}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            <SelectText label="Scope" value={name} />
          </Button>
        </Box>
      </Tooltip>
      {refusal && (
        <Typography
          variant="s3"
          role="alert"
          data-testid="why-scope-refusal"
          sx={{ color: "status.danger.fg" }}
        >
          {refusal}
        </Typography>
      )}
      {anchorEl && (
        <TopicList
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

TopicScopeMenu.propTypes = {
  /** The saved topic explanation whose measure and days the new one keeps. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Whether a start from Measure, Scope or Compare is still answering. */
  busy: PropTypes.bool.isRequired,
  setBusy: PropTypes.func.isRequired,
};
