import { useCallback, useEffect, useMemo, useRef, useState } from "react";

// The list an open session is walked through: the rows of the grid, in the
// grid's order and across its pages (`Walk` in TracesDrawer/screenTypes). Prev
// and Next need no request while the row beside it is read. Near the end of
// what is read the grid's own next page is asked for, with the same filters,
// topic and sort.
//
// Another sort or filter, or rows that were read again without the open
// session, leave it in the list it was opened from. That list is then read on
// by itself.

// With fewer rows than this below the open one the next page is asked for. A
// page takes longer than the words of a session: it has to be here before
// somebody who goes on quickly reaches the last row.
const ROWS_AHEAD = 5;
// What an open session needs of a row. The texts of the cells stay in the
// grid, which keeps only a few pages of them.
const KEPT = [
  "session_id",
  "session_name",
  "project_id",
  "user_id",
  "start_time",
  "duration",
  "total_cost",
  "total_tokens",
  "total_traces_count",
  "capture_coverage",
];
const NAME_LENGTH = 80;

const keptOf = (row) => ({
  ...Object.fromEntries(
    KEPT.filter((field) => row[field] !== undefined).map((field) => [
      field,
      row[field],
    ]),
  ),
  name:
    typeof row.first_message === "string"
      ? row.first_message.slice(0, NAME_LENGTH)
      : "",
});

/** The list with one more page. A session that came into the list again
 * further down, for the list moved between two pages, keeps its first place. */
const withPage = (list, { page, rows, isLast, goesOn, total, isAtLeast }) => {
  const elsewhere = new Set();
  list.pages.forEach((others, number) => {
    if (number !== page) others.forEach((row) => elsewhere.add(row.session_id));
  });
  const pages = new Map(list.pages).set(
    page,
    rows.map(keptOf).filter((row) => !elsewhere.has(row.session_id)),
  );
  const isDeepest = page >= Math.max(...pages.keys());
  return {
    ...list,
    pages,
    last: isLast ? page : list.last,
    total,
    isAtLeast,
    goesOn: isDeepest ? goesOn : list.goesOn,
  };
};

/** The page after the ones of a list that is read on by itself: how many there
 * are is counted from what is read, where nobody said it. */
const withPageAlone = (list, page) => {
  let count = page.rows.length;
  list.pages.forEach((rows) => {
    count += rows.length;
  });
  const isExact = page.isLast || !list.isAtLeast;
  return withPage(list, {
    ...page,
    total: page.isLast ? count : Math.max(list.total, count),
    isAtLeast: !isExact,
  });
};

const placeOf = (list, id) => {
  if (!list || !id) return null;
  let above = 0;
  for (const page of [...list.pages.keys()].sort((a, b) => a - b)) {
    const rows = list.pages.get(page);
    const at = rows.findIndex((row) => row.session_id === id);
    if (at >= 0) return { page, at, index: above + at };
    above += rows.length;
  }
  return null;
};

/** The row above (-1) or below (1): null where the list ends, undefined where
 * it is not read yet. */
const besideOf = (list, place, way) => {
  const row = list.pages.get(place.page)[place.at + way];
  if (row) return row;
  for (
    let page = place.page + way;
    page >= 0 && page <= list.last;
    page += way
  ) {
    const rows = list.pages.get(page);
    // Pages are read from the first one on: only below can one be missing.
    if (!rows) return way > 0 ? undefined : null;
    if (rows.length) return way > 0 ? rows[0] : rows.at(-1);
  }
  return null;
};

/** The page that has to be read for the walk to go on, null where there is
 * enough of the list below. */
const missingBelow = (list, place) => {
  let below = list.pages.get(place.page).length - place.at - 1;
  for (let page = place.page + 1; page <= list.last; page += 1) {
    const rows = list.pages.get(page);
    if (!rows) return below < ROWS_AHEAD ? page : null;
    below += rows.length;
  }
  return null;
};

/**
 * `shownId` is the session on the screen, `isCurrent(listId)` whether the grid
 * still shows that list, `readAlone(goesOn)` reads a list on that it does not
 * show any more, `onOpen(row, page)` opens a row; `page` is null where it is
 * not in the grid.
 *
 * `keepPage(list, page)` is told every page the grid reads: `list` is
 * `{id, key, read(page)}`, one `id` for each time the list is read anew and
 * one `key` for each query, `page` is `{page, rows, isLast, total, isAtLeast,
 * goesOn}`. `begin(id)` starts the walk at a row that was pressed.
 */
export default function useGridWalk({ shownId, isCurrent, readAlone, onOpen }) {
  const [inGrid, setInGrid] = useState(null);
  const [opened, setOpened] = useState(null);
  const [failed, setFailed] = useState(null);

  const keepPage = useCallback((list, page) => {
    setInGrid((was) =>
      withPage(
        was?.id === list.id
          ? { ...was, read: list.read }
          : { ...list, pages: new Map(), last: Infinity },
        page,
      ),
    );
  }, []);

  // Rows that were read again are walked through as soon as the open session
  // is among them. Near the end of a page that is refreshed over and over the
  // ones that know more are kept, or each time the next page would be read.
  const list = useMemo(() => {
    if (!opened || !inGrid) return opened;
    if (inGrid.id === opened.id) return inGrid;
    const place = inGrid.key === opened.key && placeOf(inGrid, shownId);
    if (!place) return opened;
    const was = placeOf(opened, shownId);
    const knowsMore =
      was &&
      missingBelow(opened, was) === null &&
      missingBelow(inGrid, place) !== null;
    return knowsMore ? opened : inGrid;
  }, [opened, inGrid, shownId]);
  useEffect(() => {
    if (list !== opened) setOpened(list);
  }, [list, opened]);

  const begin = (id) => {
    setFailed(null);
    setOpened(placeOf(inGrid, id) ? inGrid : null);
  };

  const place = useMemo(() => placeOf(list, shownId), [list, shownId]);
  const missing = place ? missingBelow(list, place) : null;
  const asked = missing === null ? null : `${list.id}:${missing}`;
  const reading = useRef(null);
  const readOn = useCallback(async () => {
    if (asked === null || reading.current === asked) return;
    reading.current = asked;
    setFailed(null);
    const alone = async () => {
      const page = await readAlone(list.goesOn);
      const add = (was) =>
        was?.id === list.id && !was.pages.has(missing)
          ? withPageAlone(was, { ...page, page: missing })
          : was;
      // Its rows stand in the grid until the new ones are there.
      setInGrid(add);
      setOpened(add);
    };
    try {
      if (!isCurrent(list.id)) await alone();
      else {
        try {
          await list.read(missing);
        } catch (error) {
          // Read anew while this page was on its way: no fault of the page.
          if (isCurrent(list.id)) throw error;
          await alone();
        }
      }
    } catch {
      setFailed(asked);
    } finally {
      if (reading.current === asked) reading.current = null;
    }
  }, [asked, isCurrent, list, missing, readAlone]);

  // The opener's functions are other ones in every drawing.
  const open = useRef(onOpen);
  open.current = onOpen;
  const walk = useMemo(() => {
    if (!place) return null;
    const prev = besideOf(list, place, -1);
    const next = besideOf(list, place, 1);
    const isFailed = next === undefined && failed === asked;
    return {
      index: place.index,
      total: list.total,
      isAtLeast: list.isAtLeast,
      prevId: prev?.session_id ?? null,
      nextId: next?.session_id ?? null,
      waiting: next === undefined && !isFailed,
      failed: isFailed,
      nameAt: (step) => (step < 0 ? prev : next)?.name ?? "",
      readOn,
      onOpen: (id) => {
        const to = placeOf(list, id);
        if (!to) return;
        open.current(
          list.pages.get(to.page)[to.at],
          isCurrent(list.id) ? to.page : null,
        );
      },
    };
  }, [asked, failed, isCurrent, list, place, readOn]);

  return { walk, keepPage, begin };
}
