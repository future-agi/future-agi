// Beside a graph that pans a long tree stops at about 45% of the panel.
// Beside a graph that fits it can take more, but keeps up to eight rows
// (within the 45% cap) even if the graph needs extra room.
const TREE_MAX_SHARE = 0.45;
const TREE_MIN_ROWS = 8;

// Stop on a row's bottom edge so its name and metrics stay visible together.
const toRowEdge = (limit, rowBottoms, contentHeight) => {
  if (contentHeight <= limit) return contentHeight;
  let height = 0;
  for (const bottom of rowBottoms) {
    if (bottom <= limit) height = Math.max(height, bottom);
  }
  return height || limit;
};

/**
 * The tree pane's height in px, or null while the tree is unmeasured.
 * Row bottoms and the content height both include the tree toolbar.
 * graphNeed is the height needed to show the graph whole, if known.
 */
export function treePaneHeight({
  panelHeight,
  contentHeight,
  rowBottoms = [],
  graphNeed = null,
  graphMinHeight = 0,
}) {
  if (!(panelHeight > 0) || !(contentHeight > 0)) return null;
  const cap = panelHeight * TREE_MAX_SHARE;
  const fitTo = (limit) => toRowEdge(limit, rowBottoms, contentHeight);
  if (!Number.isFinite(graphNeed)) return Math.round(fitTo(cap));

  const minRows = rowBottoms[TREE_MIN_ROWS - 1] ?? contentHeight;
  const kept = fitTo(Math.min(minRows, cap));
  const spare = panelHeight - Math.max(graphNeed, graphMinHeight);
  return Math.round(Math.max(kept, fitTo(spare)));
}
