/**
 * Reads one table, or the text, out of HTML that code in a sandbox wrote. The
 * HTML is gone through once, from its start to its end, and no document is made
 * of it: only its text is taken, so the work grows with the length alone.
 */
export const TABLE_ROWS = 100;
export const TABLE_COLUMNS = 50;

// How large the table is, as pandas and polars write it next to the table.
const TABLE_SIZE = /^(\d+ rows × \d+ columns|shape: \([\d_, ]+\))$/;
/** Elements whose content is not shown as text. */
const NOT_SHOWN = new Set([
  "script",
  "style",
  "template",
  "title",
  // Their text is only for a browser that can't play them.
  "audio",
  "video",
]);
/** Elements that show nothing of their own around a script or a style. */
const AROUND_CODE = new Set([
  "script",
  "style",
  "template",
  "title",
  "html",
  "head",
  "body",
  "link",
  "meta",
  "br",
]);
const HIDDEN = /\shidden(?:[\s=/]|$)/i;
/** Elements that start on a line of their own. */
const NEW_LINE = new Set(["br", "div", "li", "p"]);
const GROUPS = new Set(["table", "thead", "tbody", "tfoot"]);
const NAME = /[a-z][^\s/>]*/iy;
// Space after a quote belongs to the quote, so it is gone through only once.
const COLUMN_SPAN = /\scolspan\s*=\s*(?:["']\s*)?(\d{1,6})/i;
const ROW_SPAN = /\srowspan\s*=\s*(?:["']\s*)?(\d{1,6})/i;
// Stands between two texts while their character codes are resolved.
const BETWEEN = "\u0001";

const oneLine = (text) => text.replace(/\s+/g, " ").trim();

/** Where the tag that starts at `from` ends, or -1. A quoted > is no end. */
function endOfTag(html, from) {
  let quote = "";
  let before = "";
  for (let at = from; at < html.length; at += 1) {
    const char = html[at];
    if (quote) {
      if (char === quote) quote = "";
    } else if (char === ">") return at;
    else if ((char === '"' || char === "'") && before === "=") quote = char;
    if (char > " ") before = char;
  }
  return -1;
}

/**
 * Calls `onText(text)` and `onTag(name, isEnd, tag)` for each piece of the
 * HTML. False when it is cut off in the middle of a tag.
 */
function read(html, onText, onTag) {
  let at = 0;
  while (at < html.length) {
    const open = html.indexOf("<", at);
    if (open !== at) onText(html.slice(at, open < 0 ? html.length : open));
    if (open < 0) return true;
    if (html.startsWith("<!--", open)) {
      const end = html.indexOf("-->", open + 4);
      if (end < 0) return false;
      at = end + 3;
      continue;
    }
    const isEnd = html[open + 1] === "/";
    NAME.lastIndex = open + (isEnd ? 2 : 1);
    const name = NAME.exec(html)?.[0].toLowerCase();
    if (!name && html[open + 1] !== "!" && html[open + 1] !== "?") {
      onText("<");
      at = open + 1;
      continue;
    }
    const end = endOfTag(html, open + 1);
    if (end < 0) return false;
    at = end + 1;
    if (!name) continue;
    if (NOT_SHOWN.has(name) && !isEnd) {
      const close = new RegExp(`</${name}`, "gi");
      close.lastIndex = at;
      const found = close.exec(html);
      if (!found) return false;
      at = found.index;
    } else onTag(name, isEnd, html.slice(open, end));
  }
  return true;
}

/**
 * The texts with their character codes (&amp;) resolved, all in one go. Null
 * when they can't be told apart afterwards.
 */
function resolved(texts) {
  const joined = texts.join(BETWEEN);
  if (!joined.includes("&")) return texts;
  // Without a < it is one text, no markup. A parsed document is inert anyway.
  const { body } = new DOMParser().parseFromString(
    `<pre>${BETWEEN}${joined.replace(/</g, "&lt;")}`,
    "text/html",
  );
  const found = body.textContent.split(BETWEEN).slice(1);
  return found.length === texts.length ? found : null;
}

/** The text of HTML that isn't a table, in one line. */
export function textIn(html) {
  let text = "";
  read(
    html,
    (piece) => {
      text += piece;
    },
    (name) => {
      if (NEW_LINE.has(name)) text += " ";
    },
  );
  return oneLine(resolved([text])?.[0] ?? "");
}

/** Whether the HTML has scripts and styles only, and nothing to look at. */
export function isOnlyCode(html) {
  let isOnly = true;
  const isWhole = read(
    html,
    (text) => {
      if (text.trim()) isOnly = false;
    },
    (name, isEnd, tag) => {
      if (AROUND_CODE.has(name) || HIDDEN.test(tag)) return;
      // Of an element whose text is not shown only the end is told.
      if (!isEnd || NOT_SHOWN.has(name)) isOnly = false;
    },
  );
  return isWhole && isOnly;
}

const spanOf = (tag, given) => Math.max(1, Number(given.exec(tag)?.[1] ?? 1));

/** For each row, how many rows of its group are shown from there on. */
function rowsLeft(rows) {
  const left = [];
  for (let at = rows.length - 1; at >= 0; at -= 1)
    left[at] = rows[at + 1]?.group === rows[at].group ? left[at + 1] + 1 : 1;
  return left;
}

/**
 * -> { rows, more, caption }, or null when the HTML isn't just one table that
 * fits. No cell covers more columns or rows than are shown.
 */
export function tableOf(html) {
  if (typeof html !== "string" || !/<table/i.test(html)) return null;
  const rows = [];
  const caption = { text: "", isOpen: false };
  let tables = 0;
  let count = 0;
  let group = 0;
  let around = "";
  let row = null;
  let cell = null;
  let fits = true;
  // For each column, how many rows a cell from above still covers.
  let covered = [];

  const endRow = () => {
    row = null;
    cell = null;
  };
  const startRow = () => {
    covered = covered.map((left) => left - 1);
    count += 1;
    cell = null;
    row = { group, cells: [], end: 0 };
    if (rows.length < TABLE_ROWS) rows.push(row);
  };
  const startCell = (name, tag) => {
    if (!row) startRow();
    let from = row.end;
    while (covered[from] > 0) from += 1;
    if (from >= TABLE_COLUMNS) {
      fits = false;
      return;
    }
    const span = Math.min(spanOf(tag, COLUMN_SPAN), TABLE_COLUMNS - from);
    const down = spanOf(tag, ROW_SPAN);
    row.end = from + span;
    for (let column = from; column < row.end; column += 1)
      covered[column] = Math.max(covered[column] ?? 0, down);
    cell = { text: "", head: name === "th", span, down };
    row.cells.push(cell);
  };

  const isWhole = read(
    html,
    (text) => {
      if (cell) cell.text += text;
      else if (caption.isOpen) caption.text += text;
      else around += text;
    },
    (name, isEnd, tag) => {
      if (name === "table" && !isEnd) tables += 1;
      if (GROUPS.has(name)) {
        endRow();
        covered = [];
        group += 1;
      } else if (name === "caption") caption.isOpen = !isEnd;
      else if (name === "tr") {
        endRow();
        if (!isEnd && tables > 0) startRow();
      } else if (name === "td" || name === "th") {
        cell = null;
        if (!isEnd && tables > 0) startCell(name, tag);
      } else if (NEW_LINE.has(name)) {
        if (cell) cell.text += " ";
        else if (caption.isOpen) caption.text += " ";
      }
    },
  );
  if (!isWhole || !fits || tables !== 1 || count < 2) return null;
  if (!rows.some(({ cells }) => cells.length > 0)) return null;

  const texts = resolved([
    around,
    caption.text,
    ...rows.flatMap(({ cells }) => cells.map(({ text }) => text)),
  ])?.map(oneLine);
  // Text around the table says what it is (a model's name, a heading). It has
  // no place in a table, so such a result is shown as its text.
  if (!texts || (texts[0] && !TABLE_SIZE.test(texts[0]))) return null;
  const left = rowsLeft(rows);
  let next = 1;
  return {
    rows: rows.map(({ cells }, at) =>
      cells.map(({ head, span, down }) => {
        next += 1;
        return {
          text: texts[next],
          head,
          span,
          down: Math.min(down, left[at]),
        };
      }),
    ),
    more: count - rows.length,
    caption: [texts[1], texts[0]].filter(Boolean).join(" · "),
  };
}
