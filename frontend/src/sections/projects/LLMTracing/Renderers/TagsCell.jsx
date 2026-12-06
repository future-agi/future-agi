import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import {
  normalizeTag,
  parseTagList,
} from "src/components/traceDetail/tagUtils";
import TagChip from "src/components/traceDetail/TagChip";
import AddTagsPopover from "src/components/traceDetail/AddTagsPopover";

const MAX_VISIBLE = 2;
// Stable "no tags" value: AddTagsPopover resets its working tags whenever
// currentTags changes, so a fresh [] per render would wipe a session's adds.
const NO_TAGS = [];

const TagsCell = ({
  value,
  traceId,
  spanId,
  projectId,
  entityType,
  canEditTags = true,
  onTagsUpdated,
}) => {
  const [anchorEl, setAnchorEl] = useState(null);
  // Trace-list rows can carry tags as the stored JSON string. Parse once per
  // value so the popover gets the same array across re-renders.
  const storedTags = useMemo(() => parseTagList(value), [value]);
  const tags = storedTags ?? NO_TAGS;

  // Resolve which single entity this cell tags from the grid context (trace
  // grid vs span grid). A trace row can also carry its root span_id and the
  // popover tags spanId-first, so the explicit context prevents retagging the
  // root span; the spanId heuristic is only a fallback when no context is set.
  const isSpanRow = entityType ? entityType === "span" : Boolean(spanId);
  const targetTraceId = isSpanRow ? undefined : traceId;
  const targetSpanId = isSpanRow ? spanId : undefined;

  // Editable only when there is something to PATCH (a trace/span id), the
  // role may edit tags, and the stored list could be read: a save replaces
  // the whole list, so editing an unreadable one would drop it.
  const editable =
    Boolean(targetTraceId || targetSpanId) &&
    canEditTags &&
    storedTags !== null;

  if (tags.length === 0 && !editable) return null;

  const visible = tags.slice(0, MAX_VISIBLE);
  const overflowCount = tags.length - MAX_VISIBLE;

  const handleClick = (event) => {
    event.stopPropagation();
    setAnchorEl(event.currentTarget);
  };

  const handleKeyDown = (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      event.stopPropagation();
      setAnchorEl(event.currentTarget);
    }
  };

  // This grid is AG-Grid server-side: refreshing rebuilds the row and would
  // unmount this cell. The popover stays open across multiple adds, so the
  // grid refreshes once after close (mirroring the bulk-tag flow) rather than
  // per save, which would snap the popover shut after the first tag. The
  // popover calls onTagsUpdated once its saves have landed, so the reload
  // does not read the pre-save list.
  const handleClose = () => setAnchorEl(null);

  return (
    <>
      <Box
        onClick={editable ? handleClick : undefined}
        onKeyDown={editable ? handleKeyDown : undefined}
        onMouseDown={editable ? (e) => e.stopPropagation() : undefined}
        role={editable ? "button" : undefined}
        tabIndex={editable ? 0 : undefined}
        aria-label={
          editable ? (tags.length === 0 ? "Add tags" : "Edit tags") : undefined
        }
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          px: 1.5,
          overflow: "hidden",
          height: "100%",
          cursor: editable ? "pointer" : "default",
        }}
      >
        {visible.map((rawTag, idx) => {
          const tag = normalizeTag(rawTag);
          return (
            <TagChip
              key={`${tag.name}-${idx}`}
              name={tag.name}
              color={tag.color}
              size="small"
              readOnly
            />
          );
        })}
        {overflowCount > 0 && (
          <Typography
            sx={{
              fontSize: 12,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`+${overflowCount}`}
          </Typography>
        )}
        {tags.length === 0 && editable && (
          <Typography sx={{ fontSize: 12, color: "text.tertiary" }}>
            + Tag
          </Typography>
        )}
      </Box>
      {editable && (
        <AddTagsPopover
          open={Boolean(anchorEl)}
          anchorEl={anchorEl}
          onClose={handleClose}
          onCloseSettled={onTagsUpdated}
          traceId={targetTraceId}
          spanId={targetSpanId}
          projectId={projectId}
          currentTags={tags}
        />
      )}
    </>
  );
};

TagsCell.propTypes = {
  value: PropTypes.oneOfType([PropTypes.array, PropTypes.string]),
  traceId: PropTypes.string,
  spanId: PropTypes.string,
  // The row's project: scopes the trace tag write to that project's trace.
  projectId: PropTypes.string,
  // "trace" | "span" — which entity this grid tags. Disambiguates rows that
  // carry both ids so the right endpoint is hit.
  entityType: PropTypes.oneOf(["trace", "span"]),
  // Whether the current role may edit tags; false renders the cell read-only.
  canEditTags: PropTypes.bool,
  // Called after the popover closes and its saves have landed, so the
  // server-side grid can refresh and show the saved tags.
  onTagsUpdated: PropTypes.func,
};

export default TagsCell;
