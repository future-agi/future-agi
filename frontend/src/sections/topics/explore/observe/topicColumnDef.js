import TopicColumnCell from "./TopicColumnCell";
import TopicColumnHeader from "./TopicColumnHeader";
import {
  TOPIC_COLUMN_ID,
  TOPIC_COLUMN_NAME,
  loadTopicsForUnits,
  topicUnitIdOf,
} from "./observeTopicColumn";

/**
 * The AG Grid column for the Topic column of Observe's Sessions or Trace
 * list, from `useObserveTopicColumn`'s answer; null where the list shows
 * no Topic column. It is computed in the browser, so the list's server
 * never sorts by it.
 */
export function topicColumnDef(topicColumn, { projectId, list }) {
  if (!topicColumn?.enabled || !projectId) return null;
  return {
    colId: TOPIC_COLUMN_ID,
    headerName: TOPIC_COLUMN_NAME,
    hide: !topicColumn.visible,
    sortable: false,
    filter: false,
    resizable: true,
    minWidth: 160,
    width: 200,
    suppressHeaderMenuButton: true,
    headerComponent: TopicColumnHeader,
    headerComponentParams: { projectId, lenses: topicColumn.lenses },
    cellRenderer: TopicColumnCell,
    cellRendererParams: {
      projectId,
      list,
      unit: topicColumn.unit,
      filterLens: topicColumn.filterLens,
    },
  };
}

/**
 * Reads the topics of the rows a page of the list holds (one lookup), when
 * the list shows the Topic column.
 */
export function loadPageTopics(topicColumn, { projectId, list }, rows) {
  if (!topicColumn?.enabled || !projectId || !rows?.length) return;
  const ids = rows
    .map((row) => topicUnitIdOf(row, { list, unit: topicColumn.unit }))
    .filter(Boolean);
  if (ids.length) loadTopicsForUnits(projectId, ids);
}
