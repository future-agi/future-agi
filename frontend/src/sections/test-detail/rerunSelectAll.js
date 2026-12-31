import { getTestRunDetailColumnQuery } from "./common";

const READ_PAGE = 100;

/**
 * What a rerun of a select-all sends. The server reads `select_all` as every
 * call of the run and takes no search or filter, so over a narrowed table the
 * calls are named one by one, read with the query the table was read with
 * (`view`, the grid's context). Null when they are not the `count` calls the
 * window announced: a rerun places and pays for every call it is sent.
 */
export async function selectAllRerunCalls({
  executionId,
  view,
  excludedIds,
  count,
}) {
  const { totalRowCount, search = "", filters = [] } = view ?? {};
  if (!search && filters.length === 0) {
    return totalRowCount - excludedIds.length === count
      ? { select_all: true, call_execution_ids: excludedIds }
      : null;
  }
  const ids = new Set();
  for (let page = 0; ids.size <= count + excludedIds.length; page++) {
    const { data } = await getTestRunDetailColumnQuery(
      executionId,
      page,
      search,
      filters,
      READ_PAGE,
    ).queryFn();
    data.results.forEach((call) => ids.add(call.id));
    if (!data.next) break;
  }
  excludedIds.forEach((id) => ids.delete(id));
  return ids.size === count
    ? { select_all: false, call_execution_ids: [...ids] }
    : null;
}
