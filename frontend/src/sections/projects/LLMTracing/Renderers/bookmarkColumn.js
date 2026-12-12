import BookmarkCell from "./BookmarkCell";

export const TRACE_BOOKMARK_COLUMN_ID = "bookmark";

// A fixed, narrow first column; not part of the configurable column set.
export const TRACE_BOOKMARK_COLUMN = {
  colId: TRACE_BOOKMARK_COLUMN_ID,
  headerName: "",
  headerTooltip: "Bookmark",
  cellRenderer: BookmarkCell,
  width: 44,
  minWidth: 44,
  maxWidth: 44,
  flex: 0,
  resizable: false,
  sortable: false,
  suppressMovable: true,
  lockPosition: "left",
  lockVisible: true,
  suppressHeaderMenuButton: true,
  suppressNavigable: true,
};
