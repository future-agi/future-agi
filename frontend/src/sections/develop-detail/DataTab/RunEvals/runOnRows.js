// Run evals, prompts and computed columns on exactly the rows a person selected.
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import axios, { endpoints } from "src/utils/axios";
import { DynamicColumnOriginTypeToOperationType } from "../common";
import { getPromptDependencyIds } from "../dependentColumns";
import { rowsWord } from "../Versions/classicWrites";

const requestsFor = (items, rowIds) => {
  const evals = items.filter((item) => item.originType === "eval");
  const prompts = items.filter((item) => item.originType === "run_prompt");
  const requests = [];
  if (evals.length)
    requests.push({
      items: evals,
      url: endpoints.develop.evaluateRows(),
      body: {
        user_eval_metric_ids: evals.map((item) => item.field),
        row_ids: rowIds,
        selected_all_rows: false,
      },
    });
  if (prompts.length)
    requests.push({
      items: prompts,
      url: endpoints.develop.evaluateRunRows(),
      body: {
        run_prompt_ids: prompts.map((item) => item.field),
        row_ids: rowIds,
        selected_all_rows: false,
      },
    });
  items.forEach((item) => {
    const operation = DynamicColumnOriginTypeToOperationType[item.originType];
    if (!operation) return;
    requests.push({
      items: [item],
      url: endpoints.develop.addColumns.updateDynamicColumn(item.field),
      // Without row_ids the server runs the whole column.
      body: { operation_type: operation, row_ids: rowIds },
    });
  });
  return requests;
};

/**
 * Start the items on these rows. Each request answers for itself: one that is
 * refused must not hide that others started, or a second click pays twice.
 * @returns {Promise<{started: {items, result}[], refused: {items, error}[]}>}
 */
export async function startOnRows(items, rowIds) {
  // An empty list of rows must never reach the server as a request.
  const requests = rowIds.length ? requestsFor(items, rowIds) : [];
  const answers = await Promise.allSettled(
    requests.map(({ url, body }) => axios.post(url, body)),
  );
  const started = [];
  const refused = [];
  answers.forEach((answer, index) => {
    const { items: asked } = requests[index];
    if (answer.status === "fulfilled")
      started.push({ items: asked, result: answer.value?.data?.result ?? {} });
    else refused.push({ items: asked, error: answer.reason });
  });
  return { started, refused };
}

/**
 * What is running now, not that it finished. Cells are named only when every
 * answer counts them. A prompt's evals that were also picked count once.
 */
export function startedMessage(started, rowCount) {
  const results = started.map(({ result }) => ({
    columns: result.columns ?? (result.column_id ? [result.column_id] : []),
    rows: Number(result.rows) || 0,
    cells: Number(result.cells) || 0,
  }));
  const named = (r) => r.columns.length > 0 && r.rows > 0;
  if (!results.length || !results.every((r) => r.cells || named(r)))
    return `Running on ${rowsWord(rowCount)}`;
  const cells = results.every(named)
    ? new Set(results.flatMap((r) => r.columns)).size *
      Math.max(...results.map((r) => r.rows))
    : results.reduce(
        (sum, r) => sum + (r.cells || r.columns.length * r.rows),
        0,
      );
  return `Running ${cells} cell${cells === 1 ? "" : "s"}`;
}

/** The columns an item writes; an eval writes its result and its reasons. */
const columnsOf = (item) =>
  [
    { id: item.columnId, name: item.columnName },
    { id: item.reasonColumnId, name: item.reasonColumnName },
  ].filter(({ id }) => id);

/**
 * Split the picked items: `first` can start at once; `later` read a column that
 * is picked too, in the order they can run. Started together, they would read a
 * value that was just cleared.
 *
 * `surelyReads` is `dependsOn` without what an item only may read: the whole
 * row, or a name inside a longer tag. For such a column it does not wait when
 * that column waits for it.
 */
export function orderByInputs(items) {
  const writers = new Map(
    items.flatMap((item) => columnsOf(item).map(({ id }) => [id, item])),
  );
  const writersOf = (item, columnIds) => [
    ...new Set(
      (columnIds ?? [])
        .map((id) => writers.get(id))
        .filter((input) => input && input !== item),
    ),
  ];
  const reads = new Map(
    items.map((item) => [item, writersOf(item, item.dependsOn)]),
  );
  const inputsOf = (item) => reads.get(item);
  const waitsFor = (item, other, seen = new Set()) =>
    inputsOf(item).some((input) => {
      if (input === other) return true;
      if (seen.has(input)) return false;
      seen.add(input);
      return waitsFor(input, other, seen);
    });
  items.forEach((item) => {
    const sure = writersOf(item, item.surelyReads ?? item.dependsOn);
    reads.set(
      item,
      inputsOf(item).filter(
        (input) => sure.includes(input) || !waitsFor(input, item),
      ),
    );
  });

  const first = items.filter((item) => !inputsOf(item).length);
  const done = new Set(first);
  const later = [];
  let waiting = items.filter((item) => !done.has(item));
  while (waiting.length) {
    const ready = waiting.filter((item) =>
      inputsOf(item).every((input) => done.has(input)),
    );
    // Columns that read each other have no right order: take them as they come,
    // but not a column that only reads one of them.
    const next = ready.length
      ? ready
      : [waiting.find((item) => waitsFor(item, item))];
    next.forEach((item) => {
      // Only what runs before it, or two such columns wait for each other.
      const inputs = inputsOf(item).filter((input) => done.has(input));
      done.add(item);
      if (inputs.length) later.push({ item, inputs });
      else first.push(item);
    });
    waiting = waiting.filter((item) => !done.has(item));
  }
  return { first, later };
}

/**
 * Take out of `later` what reads one of `columns`: it would run, and cost money,
 * on a value that is old or not there yet.
 */
function dropReaders(later, columns, why) {
  const reasons = new Map(
    columns.map((item) => [item, `${item.content} ${why}.`]),
  );
  const dropped = new Map();
  const waiting = later.filter(({ item, inputs }) => {
    const input = inputs.find((candidate) => reasons.has(candidate));
    if (!input) return true;
    const reason = reasons.get(input);
    reasons.set(item, reason);
    dropped.set(reason, [...(dropped.get(reason) ?? []), item]);
    return false;
  });
  const refused = [...dropped].map(([reason, items]) => ({
    items,
    error: new Error(reason),
  }));
  return { waiting, refused };
}

/**
 * The table does not say what a prompt reads, so ask for its settings, but only
 * when another picked column could be what it reads. A prompt whose settings
 * can't be read does not run: its input could be a value that was just cleared.
 */
async function readPromptInputs(items) {
  const columns = items.flatMap(columnsOf);
  const refused = [];
  if (columns.length < 2) return { items, refused };
  const read = await Promise.all(
    items.map(async (item) => {
      if (item.originType !== "run_prompt") return item;
      try {
        const answer = await axios.get(
          endpoints.develop.runPrompt.getRunPrompt(),
          { params: { column_id: item.columnId } },
        );
        const { config } = answer.data.result;
        return {
          ...item,
          dependsOn: getPromptDependencyIds(config, columns),
          surelyReads: getPromptDependencyIds(config, columns, {
            onlySure: true,
          }),
        };
      } catch (error) {
        refused.push({ items: [item], error });
        return item;
      }
    }),
  );
  return { items: read, refused };
}

/**
 * Start the picked items on these rows. `later` holds what must wait, because
 * it reads a column that runs now too: give it to startAfterInputs.
 */
export async function startPicked(picked, rowIds) {
  const { items, refused: unread } = await readPromptInputs(picked);
  const { first, later } = orderByInputs(items);
  const unreadItems = unread.flatMap((refusal) => refusal.items);
  const answer = await startOnRows(
    first.filter((item) => !unreadItems.includes(item)),
    rowIds,
  );
  const refused = [...unread, ...answer.refused];
  const rest = dropReaders(
    later,
    refused.flatMap((refusal) => refusal.items),
    "did not start",
  );
  return {
    started: answer.started,
    refused: [...refused, ...rest.refused],
    later: rest.waiting,
  };
}

const BUSY = new Set([
  "Running",
  "Queued",
  "NotStarted",
  "Editing",
  "PartialRun",
  "Processing",
]);
// The grid's own pace for running columns, for as long as a prompt may run
// (run_prompt.py run_all_prompts_task).
const POLL_MS = 5000;
const MAX_POLLS = (4 * 60 * 60 * 1000) / POLL_MS;
// An eval shows as running only once its worker has it.
const POLLS_TO_START = 3;
// One failed read says nothing about the columns.
const MAX_FAILED_READS = 3;

/**
 * Start the items of `later` once the columns they read have stopped. What is
 * ready at the same time starts together: ten evals of one answer are one run.
 */
export async function startAfterInputs({
  later,
  rowIds,
  readColumns,
  onAnswer,
  wait = (ms) =>
    new Promise((resolve) => {
      setTimeout(resolve, ms);
    }),
}) {
  // The started columns that others wait for, and what was seen of them since.
  const runs = new Map();
  const follow = (items) =>
    items.forEach((item) =>
      runs.set(item, { polls: 0, wasBusy: false, stopped: false }),
    );
  const notStarted = later.map(({ item }) => item);
  follow(
    later
      .flatMap(({ inputs }) => inputs)
      .filter((input) => !notStarted.includes(input)),
  );

  let waiting = later;
  let failedReads = 0;
  while (waiting.length) {
    await wait(POLL_MS);
    let columns;
    try {
      columns = await readColumns();
      failedReads = 0;
    } catch (error) {
      failedReads += 1;
      if (failedReads < MAX_FAILED_READS) continue;
      onAnswer({
        started: [],
        refused: [{ items: waiting.map(({ item }) => item), error }],
      });
      return;
    }
    const statuses = new Map(columns.map(({ id, status }) => [id, status]));
    runs.forEach((run, item) => {
      const busy = BUSY.has(statuses.get(item.columnId));
      run.polls += 1;
      run.stopped = !busy && (run.wasBusy || run.polls >= POLLS_TO_START);
      run.wasBusy = run.wasBusy || busy;
    });

    const ready = waiting
      .filter(({ inputs }) => inputs.every((input) => runs.get(input)?.stopped))
      .map(({ item }) => item);
    if (ready.length) {
      const { started, refused } = await startOnRows(ready, rowIds);
      follow(ready);
      const rest = dropReaders(
        waiting.filter(({ item }) => !ready.includes(item)),
        refused.flatMap((refusal) => refusal.items),
        "did not start",
      );
      waiting = rest.waiting;
      onAnswer({ started, refused: [...refused, ...rest.refused] });
    }

    const overdue = [...runs]
      .filter(([, run]) => !run.stopped && run.polls >= MAX_POLLS)
      .map(([item]) => item);
    const rest = dropReaders(waiting, overdue, "is still running");
    waiting = rest.waiting;
    if (rest.refused.length) onAnswer({ started: [], refused: rest.refused });
  }
}

/**
 * The dataset's columns with their status. Two rows, not one: the server counts
 * the whole dataset again for each one-row read (the filter bar's), and this is
 * read every 5 seconds.
 */
export async function readDatasetColumns(datasetId) {
  const response = await getDatasetQueryOptions(datasetId, 0, [], [], "", {
    pageSize: 2,
  }).queryFn();
  return response?.data?.result?.column_config ?? [];
}

export const namesOf = (items) => items.map((item) => item.content).join(", ");
