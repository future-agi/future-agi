import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { IconButton, Tooltip } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import {
  setTraceBookmark,
  TRACE_BOOKMARK_ERROR,
} from "src/api/project/trace-bookmark";

/**
 * Star toggle for a trace's bookmark, shared by the trace list row and the
 * trace drawer header. The star flips at once (`onChange(next)`); a failed
 * request flips it back (`onChange(previous)`) and says so. `onSaved` runs
 * once the server has stored the new bookmark.
 */
const TraceBookmarkButton = ({
  traceId,
  projectId,
  bookmarked = false,
  disabled = false,
  onChange,
  onSaved,
  iconSize = 16,
  sx,
}) => {
  const [current, setCurrent] = useState(Boolean(bookmarked));
  const [saving, setSaving] = useState(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // Follow the source (row data, trace detail) whenever it changes.
  useEffect(() => {
    setCurrent(Boolean(bookmarked));
  }, [bookmarked, traceId, projectId]);

  const handleClick = useCallback(
    (event) => {
      // Inside a grid row: the click toggles the bookmark, it does not open
      // the trace.
      event.stopPropagation();
      if (saving || !traceId || !projectId) return;
      const previous = current;
      const next = !previous;
      setCurrent(next);
      setSaving(true);
      onChange?.(next);
      setTraceBookmark({ traceId, projectId, bookmarked: next })
        .then((stored) => {
          if (mounted.current) setCurrent(stored);
          if (stored !== next) onChange?.(stored);
          onSaved?.(stored);
        })
        .catch(() => {
          if (mounted.current) setCurrent(previous);
          onChange?.(previous);
          enqueueSnackbar(TRACE_BOOKMARK_ERROR, { variant: "error" });
        })
        .finally(() => {
          if (mounted.current) setSaving(false);
        });
    },
    [current, onChange, onSaved, projectId, saving, traceId],
  );

  const label = current ? "Remove bookmark" : "Bookmark trace";
  return (
    // `disabled` is set only for a role that can't write.
    <Tooltip
      title={disabled ? "Viewers can't bookmark traces." : label}
      arrow
      placement="bottom"
    >
      <span style={{ display: "inline-flex" }}>
        <IconButton
          type="button"
          size="small"
          aria-label={label}
          aria-pressed={current}
          onClick={handleClick}
          onMouseDown={(event) => event.stopPropagation()}
          disabled={disabled || !traceId || !projectId}
          sx={sx}
        >
          <Iconify
            icon={current ? "solar:star-bold" : "solar:star-linear"}
            width={iconSize}
            sx={{ color: current ? "warning.main" : "text.disabled" }}
          />
        </IconButton>
      </span>
    </Tooltip>
  );
};

TraceBookmarkButton.propTypes = {
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  bookmarked: PropTypes.bool,
  disabled: PropTypes.bool,
  onChange: PropTypes.func,
  onSaved: PropTypes.func,
  iconSize: PropTypes.number,
  sx: PropTypes.object,
};

export default TraceBookmarkButton;
