import React, { useCallback } from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import TraceBookmarkButton from "src/components/traceDetail/TraceBookmarkButton";

/**
 * Trace list star: toggles the row trace's bookmark. The row's own project
 * pins the request (org-scoped lists span projects); a project route is the
 * fallback. The row is updated optimistically and restored on failure.
 */
const BookmarkCell = ({ data, node, context }) => {
  const traceId = data?.trace_id;
  const projectId = data?.project_id || context?.projectId || undefined;
  const handleChange = useCallback(
    (bookmarked) => {
      const row = node?.data || data;
      if (!row || typeof node?.setData !== "function") return;
      // The row itself, not a copy: the list's kept page holds this object.
      row.bookmarked = bookmarked;
      node.setData(row);
    },
    [data, node],
  );

  if (!traceId) return null;
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        height: "100%",
      }}
    >
      <TraceBookmarkButton
        traceId={traceId}
        projectId={projectId}
        bookmarked={data?.bookmarked === true}
        disabled={context?.canBookmark === false}
        onChange={handleChange}
        iconSize={14}
      />
    </Box>
  );
};

BookmarkCell.propTypes = {
  data: PropTypes.object,
  node: PropTypes.object,
  context: PropTypes.object,
};

export default BookmarkCell;
