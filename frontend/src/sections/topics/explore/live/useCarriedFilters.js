import { useEffect, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { endpoints, readQuery } from "src/utils/axios";
import { FILTER_VALUE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";
import {
  mergeTraceFilterProperties,
  useTraceFilterProperties,
} from "src/sections/projects/LLMTracing/TraceFilterPanel";
import { mapLimit } from "src/sections/common/export/resultsExport";
import { hubFilterConfig } from "../TopicsScope";

// A switch to another project in the hub carries its Topics filters along.
// The new project keeps the ones it has and says that it removed the rest:
// a property it lacks, or a System field's values it never sees.

const VALUE_CHECK_PAGE = 20;
// How long the check of a row's values may take, in all.
const VALUE_CHECK_MS = 15000;
// The most pages one value's check reads.
const VALUE_CHECK_PAGES = 12;
// The most values read at once.
const VALUE_CHECK_WORKERS = 4;

/**
 * One value's search, following the list's continuation pages (the list
 * reads its values a slice of time at a time, so a page can come back
 * empty with more to read) until the value is listed, the list is whole,
 * or the time or page budget runs out, or `signal` aborts (the check is no
 * longer wanted: no further page is asked for). Answers as one page: listed
 * values, `has_more: false` once whole, `has_more: true` when it can't tell.
 */
export async function readWholeValuePage(read, value, budgetMs, signal) {
  const deadline = Date.now() + budgetMs;
  let cursor = null;
  for (let n = 0; n < VALUE_CHECK_PAGES; n += 1) {
    const left = deadline - Date.now();
    if (left <= 0 || signal?.aborted) break;
    // Each page is read in turn: the next one needs this one's cursor.
    // eslint-disable-next-line no-await-in-loop
    const page = await read(cursor, left);
    if (!page) return null;
    if (signal?.aborted) break;
    const listed = (page.values ?? []).some(
      (option) => String(option?.value) === String(value),
    );
    if (listed) return page;
    if (page.has_more === false) return { values: [], has_more: false };
    if (!page.next_cursor || page.next_cursor === cursor) break;
    cursor = page.next_cursor;
  }
  return { values: [], has_more: true };
}

/** The first carried System row that picks listed values, or null. */
export function valueListRow(rows) {
  return (
    (rows ?? []).find(
      (row) =>
        row.fieldCategory === "system" &&
        row.operator === "in" &&
        Array.isArray(row.value) &&
        row.value.length > 0 &&
        String(row.registryId ?? "").startsWith("system_attribute:"),
    ) ?? null
  );
}

/**
 * Whether a project sees any of a row's values, from one read per value
 * (the filter's own value search): true when one is listed, false only
 * when every read came back whole without them, null when it can't tell.
 */
export function valuesSeen(values, pages) {
  const listed = pages.some((page, index) =>
    (page?.values ?? []).some(
      (option) => String(option?.value) === String(values[index]),
    ),
  );
  if (listed) return true;
  return pages.every((page) => page && page.has_more === false) ? false : null;
}

/**
 * Whether a project sees any of `values`, read VALUE_CHECK_WORKERS at a time
 * within one `budgetMs`. `readValue(value, cursor, left, stopSignal)` reads
 * one page. The check stops at the first listed value, when the budget runs
 * out or when `signal` aborts: no further read starts, reads in flight get
 * the stop signal, and a value not read whole answers "can't tell".
 */
export async function readValuesSeen(values, readValue, budgetMs, signal) {
  const stop = new AbortController();
  const halt = () => stop.abort();
  const deadline = Date.now() + budgetMs;
  const timer = setTimeout(halt, budgetMs);
  signal?.addEventListener("abort", halt);
  if (signal?.aborted) halt();
  // A read that ignores its signal can't hold the answer past the stop.
  const stopped = new Promise((resolve) => {
    if (stop.signal.aborted) resolve();
    else stop.signal.addEventListener("abort", () => resolve());
  });
  const pages = new Array(values.length).fill(null);
  let listed = false;
  try {
    await Promise.race([
      mapLimit(values, VALUE_CHECK_WORKERS, async (value, index) => {
        if (stop.signal.aborted) return null;
        // A read that fails proves nothing: its page stays null.
        const page = await readWholeValuePage(
          (cursor, left) => readValue(value, cursor, left, stop.signal),
          value,
          deadline - Date.now(),
          stop.signal,
        ).catch(() => null);
        pages[index] = page;
        if (valuesSeen([value], [page])) {
          listed = true;
          halt();
        }
        return page;
      }),
      stopped,
    ]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", halt);
    halt();
  }
  return listed ? true : valuesSeen(values, pages);
}

// Whether the project sees the carried row's values: `{pending, seen}`.
function useCarriedValuesSeen(projectId, row) {
  const key =
    projectId && row
      ? JSON.stringify([projectId, row.registryId, row.value])
      : null;
  const [read, setRead] = useState({ key: null, seen: null });
  useEffect(() => {
    if (!key) return undefined;
    let live = true;
    // A switch away or an unmount stops every value's chain of pages.
    const controller = new AbortController();
    const [project, registryId, values] = JSON.parse(key);
    const [, source, ...name] = String(registryId).split(":");
    // The value list's own read (a POST, as the value picker sends it),
    // with its continuation pages. The carried filters wait for it, so it
    // gets VALUE_CHECK_MS in all; a read that runs out keeps the row. A long
    // list of unlisted values that can't all be read whole, 4 at a time, in
    // that time is kept too: the wait stays bounded rather than growing with
    // the list.
    readValuesSeen(
      values,
      (value, cursor, left, stop) =>
        readQuery(endpoints.dashboard.filterValues, {
          timeout: Math.min(FILTER_VALUE_REQUEST_TIMEOUT_MS, left),
          signal: stop,
          params: {
            property_id: registryId,
            metric_name: name.join(":"),
            metric_type: "system_metric",
            project_ids: project,
            source,
            search: String(value),
            page_size: VALUE_CHECK_PAGE,
            ...(cursor ? { cursor } : {}),
          },
        }).then((res) => res.data?.result ?? null),
      VALUE_CHECK_MS,
      controller.signal,
    )
      // A read that fails proves nothing: the row stays.
      .catch(() => null)
      .then((seen) => {
        if (live) setRead({ key, seen });
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [key]);
  return {
    pending: Boolean(key) && read.key !== key,
    seen: read.key === key ? read.seen : null,
  };
}

/**
 * Which carried panel rows a project has: `{kept, dropped}`. A row stays
 * when the project's filter fields list its property. An attribute, eval
 * or annotation the fields don't list also stays while they are not
 * complete (more catalog pages, or a failed read), since that can't prove
 * it missing; System fields are always complete.
 */
export function supportedRows(rows, properties, complete) {
  const kept = [];
  const dropped = [];
  for (const row of rows ?? []) {
    const listed = (properties ?? []).some(
      (property) =>
        property.id === row.field &&
        (!row.fieldCategory ||
          !property.category ||
          property.category === row.fieldCategory),
    );
    const unsure =
      !complete && Boolean(row.fieldCategory) && row.fieldCategory !== "system";
    (listed || unsure ? kept : dropped).push(row);
  }
  return { kept, dropped };
}

/** The notice when a switch removed filters: in the project's name. */
export const removedNote = (name) =>
  `Filters that ${name || "this project"} does not have were removed.`;

/**
 * Applies the filters a project switch carried to this project's Topics,
 * once its filter fields are read: those it has, with a notice when any
 * were removed.
 */
export function useCarriedFilters({
  store,
  projectId,
  unit,
  voice = false,
  projectName,
  onApply,
}) {
  const carried = store?.peekCarried?.() ?? null;
  const config = hubFilterConfig(unit, voice);
  const catalog = useTraceFilterProperties(projectId, {
    enabled: Boolean(carried),
    sourceScope: voice ? "voice_calls" : config.attributeSource || "traces",
    isSimulator: voice,
  });
  // An attribute the catalog's first page does not list can't be called
  // missing while more pages wait, so the catalog is searched for its key:
  // a key this project lacks is then removed rather than kept to match
  // nothing.
  const attributeKey =
    (carried?.rows ?? []).find((row) => row.fieldCategory === "attribute")
      ?.field ?? "";
  const searched = useTraceFilterProperties(projectId, {
    enabled: Boolean(carried) && Boolean(attributeKey),
    sourceScope: voice ? "voice_calls" : config.attributeSource || "traces",
    isSimulator: voice,
    search: attributeKey,
  });
  // A System field's values: Model = gpt-5.1-mini carried to a project
  // that never sees that model would match nothing.
  const valueRow = valueListRow(carried?.rows);
  const values = useCarriedValuesSeen(carried ? projectId : null, valueRow);
  const ready =
    Boolean(carried) &&
    !catalog.isLoading &&
    !(attributeKey && searched.isLoading) &&
    !values.pending;
  useEffect(() => {
    if (!ready) return;
    const taken = store.takeCarried();
    if (!taken) return;
    const properties = mergeTraceFilterProperties({
      tab: config.tab,
      isSpansView: false,
      source: config.source,
      propertyNamespace: config.propertyNamespace,
      dynamicProperties: [
        ...(catalog.data ?? []),
        ...(attributeKey ? searched.data ?? [] : []),
      ],
      filterFields: config.filterFields,
    });
    // The search for the carried attribute's key settles it, read whole.
    const keySettled =
      Boolean(attributeKey) && !searched.hasNextPage && !searched.isError;
    const complete =
      (!catalog.hasNextPage && !catalog.isError) ||
      (keySettled &&
        taken.rows.every(
          (row) =>
            !row.fieldCategory ||
            row.fieldCategory === "system" ||
            row.field === attributeKey,
        ));
    const supported = supportedRows(taken.rows, properties, complete);
    // A value row whose values this project never sees goes too.
    const unseen = (row) =>
      values.seen === false &&
      row.field === valueRow?.field &&
      row.registryId === valueRow?.registryId;
    const kept = supported.kept.filter((row) => !unseen(row));
    const dropped = [...supported.dropped, ...supported.kept.filter(unseen)];
    if (kept.length) onApply(kept);
    if (dropped.length)
      enqueueSnackbar(removedNote(projectName), { variant: "info" });
  }, [
    ready,
    store,
    config.tab,
    config.source,
    config.propertyNamespace,
    config.filterFields,
    catalog.data,
    catalog.hasNextPage,
    catalog.isError,
    attributeKey,
    searched.data,
    searched.hasNextPage,
    searched.isError,
    valueRow,
    values.seen,
    onApply,
    projectName,
  ]);
}
