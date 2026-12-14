export const NUMBER_OF_ROWS_THAT_CAN_BE_SELECTED = 20;

// A file selection is null, or { all, ids, rows }: the chosen file ids, the
// chosen rows the grid has loaded, and whether it came from select-all. An
// empty selection is always null.

export const withFile = (selection, row) =>
  selection?.ids.includes(row.id)
    ? selection
    : {
        all: selection?.all ?? false,
        ids: [...(selection?.ids ?? []), row.id],
        rows: [...(selection?.rows ?? []), row],
      };

export const withoutFile = (selection, id) => {
  if (!selection?.ids.includes(id)) return selection;
  const ids = selection.ids.filter((fileId) => fileId !== id);
  if (ids.length === 0) return null;
  return {
    ...selection,
    ids,
    rows: selection.rows.filter((row) => row.id !== id),
  };
};

// Keep only the files a newer result for the same search still lists; a
// refresh never adds files to a selection.
export const narrowToLoaded = (selection, loaded) => {
  if (!selection) return selection;
  const listed = new Set(loaded?.ids);
  const ids = selection.ids.filter((id) => listed.has(id));
  if (ids.length === selection.ids.length) return selection;
  if (ids.length === 0) return null;
  return {
    ...selection,
    ids,
    rows: selection.rows.filter((row) => listed.has(row.id)),
  };
};
