// HO D4: the optional Row info cells (Comments, Assigned to, Tags) and
// their column definitions. One read per dataset, shared by every cell
// (react-query caches it under the W4 / W5 keys).
import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useAssignments, useDatasetComments } from "src/api/develop/row-collab";
import TagChips from "src/sections/common/Tags/TagChips";
import { useTags } from "src/sections/common/Tags/useTags";
import {
  assigneesByRow,
  commentsByRow,
  commentsCellText,
  rowTagNames,
  tagRecordsFor,
} from "./collabColumns";

const cellSx = { display: "flex", alignItems: "center", height: "100%", px: 1 };

const Empty = () => (
  <Typography typography="s2" color="text.disabled">
    –
  </Typography>
);

// The reads cover the whole dataset, and a scrolling grid mounts cells all the
// time: a mounting cell uses the read that is there for five minutes, also
// a failed one. Saving a comment or an assignment refreshes it at once.
const ONE_READ = { staleTime: 5 * 60 * 1000, retryOnMount: false };

// The rows of one read are sorted out once, not once per cell.
const perRead = (sortOut) => {
  const done = new WeakMap();
  return (read) => {
    if (!read) return {};
    if (!done.has(read)) done.set(read, sortOut(read));
    return done.get(read);
  };
};
const commentsOf = perRead(commentsByRow);
const assigneesOf = perRead(assigneesByRow);

const NotLoaded = () => (
  <Typography typography="s2" color="text.secondary" noWrap>
    Couldn&apos;t load
  </Typography>
);

export const CommentsCell = ({ data, datasetId }) => {
  const read = useDatasetComments(datasetId, { status: "all" }, ONE_READ);
  const byRow = commentsOf(read.data);
  const text = commentsCellText(byRow[data?.row_id]);
  return (
    <Box sx={cellSx} data-testid="cell-comments">
      {!read.data ? (
        read.isError && <NotLoaded />
      ) : text ? (
        <Typography
          typography="s2"
          color={byRow[data?.row_id]?.open ? "text.primary" : "text.secondary"}
          noWrap
        >
          {text}
        </Typography>
      ) : (
        <Empty />
      )}
    </Box>
  );
};

export const AssignedCell = ({ data, datasetId }) => {
  const read = useAssignments(datasetId, { status: "open" }, ONE_READ);
  const names = assigneesOf(read.data)[data?.row_id] ?? [];
  return (
    <Box sx={cellSx} data-testid="cell-assigned">
      {!read.data ? (
        read.isError && <NotLoaded />
      ) : names.length ? (
        <Typography typography="s2" noWrap title={names.join(", ")}>
          {names.join(", ")}
        </Typography>
      ) : (
        <Empty />
      )}
    </Box>
  );
};

export const TagsCell = ({ data }) => {
  const { data: reg } = useTags();
  const names = rowTagNames(data);
  const tags = tagRecordsFor(names, reg?.tags);
  return (
    <Box sx={cellSx} data-testid="cell-tags">
      {tags.length ? <TagChips tags={tags} max={3} /> : <Empty />}
    </Box>
  );
};

const cellPropTypes = {
  data: PropTypes.object,
  datasetId: PropTypes.string,
};
CommentsCell.propTypes = cellPropTypes;
AssignedCell.propTypes = cellPropTypes;
TagsCell.propTypes = cellPropTypes;
