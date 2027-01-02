import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import {
  normalizeTag,
  normalizeTags,
} from "src/components/traceDetail/tagUtils";
import TagChip from "src/components/traceDetail/TagChip";
import AddTagsPopover from "src/components/traceDetail/AddTagsPopover";

const MAX_VISIBLE = 2;

const TagsCell = ({
  value,
  traceId,
  spanId,
  entityType,
  canEditTags = true,
  onTagsUpdated,
}) => {
  const [anchorEl, setAnchorEl] = useState(null);
  const openRef = useRef(false);
  // The tags stored while the popover is open; null when none were saved.
  const savedTagsRef = useRef(null);
  const tags = normalizeTags(value);

  // Resolve which single entity this cell tags from the grid context (trace
  // grid vs span grid). A trace row can also carry its root span_id and the
  // popover tags spanId-first, so the explicit context prevents retagging the
  // root span; the spanId heuristic is only a fallback when no context is set.
  const isSpanRow = entityType ? entityType === "span" : Boolean(spanId);
  const targetTraceId = isSpanRow ? undefined : traceId;
  const targetSpanId = isSpanRow ? spanId : undefined;

  // Editable only when there is something to PATCH (a trace/span id) AND the
  // role may edit tags. Otherwise the cell stays a passive display.
  const editable = Boolean(targetTraceId || targetSpanId) && canEditTags;

  if (tags.length === 0 && !editable) return null;

  const visible = tags.slice(0, MAX_VISIBLE);
  const overflowCount = tags.length - MAX_VISIBLE;

  const openPopover = (event) => {
    openRef.current = true;
    setAnchorEl(event.currentTarget);
  };

  const handleClick = (event) => {
    event.stopPropagation();
    openPopover(event);
  };

  const handleKeyDown = (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      event.stopPropagation();
      openPopover(event);
    }
  };

  const handleSaved = (savedTags) => {
    // Saved after the popover was closed: nothing else will report it.
    if (!openRef.current) onTagsUpdated?.(savedTags);
    else savedTagsRef.current = savedTags;
  };

  const handleClose = () => {
    openRef.current = false;
    setAnchorEl(null);
    // Updating the row rebuilds it and would unmount this cell. The popover
    // stays open across multiple adds, so we report the last saved tags once
    // on close rather than per save, which would snap the popover shut after
    // the first tag. Closing without a save reports nothing.
    const savedTags = savedTagsRef.current;
    savedTagsRef.current = null;
    if (savedTags) onTagsUpdated?.(savedTags);
  };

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
              fontSize: 11,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`+${overflowCount}`}
          </Typography>
        )}
        {tags.length === 0 && editable && (
          <Typography sx={{ fontSize: 11, color: "text.tertiary" }}>
            + Tag
          </Typography>
        )}
      </Box>
      {editable && (
        <AddTagsPopover
          open={Boolean(anchorEl)}
          anchorEl={anchorEl}
          onClose={handleClose}
          onSuccess={handleSaved}
          traceId={targetTraceId}
          spanId={targetSpanId}
          currentTags={value}
        />
      )}
    </>
  );
};

TagsCell.propTypes = {
  value: PropTypes.oneOfType([PropTypes.array, PropTypes.string]),
  traceId: PropTypes.string,
  spanId: PropTypes.string,
  // "trace" | "span" — which entity this grid tags. Disambiguates rows that
  // carry both ids so the right endpoint is hit.
  entityType: PropTypes.oneOf(["trace", "span"]),
  // Whether the current role may edit tags; false renders the cell read-only.
  canEditTags: PropTypes.bool,
  // Called with the stored tags when the popover closes after a save, so the
  // server-side grid can show them. Not called when nothing was saved.
  onTagsUpdated: PropTypes.func,
};

export default TagsCell;
