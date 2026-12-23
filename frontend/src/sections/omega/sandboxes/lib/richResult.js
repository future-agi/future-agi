import { MOST_PARTS, drawnParts } from "./drawnParts";

/**
 * What to show for one result of a Python cell. A result carries the same
 * value in several forms (a chart as PNG and as text, a table as HTML and as
 * text). Everything in it was written by code in the sandbox, so none of it is
 * ever put into the page as markup: pictures are only image sources, and of an
 * HTML table only the text of its cells is taken.
 */
const BASE64 = /^[A-Za-z0-9+/=\s]+$/;
const TABLE_ROWS = 100;
const TABLE_COLUMNS = 50;
// How large the table is, as pandas and polars write it next to the table.
const TABLE_SIZE = /^(\d+ rows × \d+ columns|shape: \([\d_, ]+\))$/;
const PICTURES = new Set(["png", "jpeg", "svg"]);

const filled = (value) => typeof value === "string" && value.length > 0;
const oneLine = (node) => (node?.textContent ?? "").replace(/\s+/g, " ").trim();

function picture(result) {
  for (const [form, type] of [
    ["png", "image/png"],
    ["jpeg", "image/jpeg"],
  ]) {
    if (filled(result[form]) && BASE64.test(result[form]))
      return {
        src: `data:${type};base64,${result[form].replace(/\s/g, "")}`,
        extension: form === "png" ? "png" : "jpg",
      };
  }
  // As an image source an SVG can't run scripts or load anything.
  if (filled(result.svg)) {
    const parts = drawnParts(result.svg);
    return {
      src: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(result.svg)}`,
      extension: "svg",
      notDrawn: parts === null ? "unknown" : parts > MOST_PARTS && "large",
    };
  }
  return null;
}

/** The text of a table's cells, or null when the HTML isn't just one table. */
export function tableOf(html) {
  if (!filled(html)) return null;
  // A parsed document is inert: no script runs and nothing is loaded.
  const { body } = new DOMParser().parseFromString(html, "text/html");
  for (const hidden of body.querySelectorAll("style, script, template"))
    hidden.remove();
  const tables = body.querySelectorAll("table");
  if (tables.length !== 1) return null;
  const [table] = tables;
  // Text around the table says what it is (a model's name, a heading). It has
  // no place in a table, so such a result is shown as its text.
  table.remove();
  const around = oneLine(body);
  if (around && !TABLE_SIZE.test(around)) return null;

  const all = table.querySelectorAll("tr");
  let widest = 0;
  for (const row of all) widest = Math.max(widest, row.children.length);
  if (all.length < 2 || widest === 0 || widest > TABLE_COLUMNS) return null;
  const rows = [];
  for (const row of all) {
    if (rows.length === TABLE_ROWS) break;
    rows.push(
      [...row.children].map((cell) => ({
        text: cell.textContent.trim(),
        head: cell.tagName === "TH",
        span: Number(cell.getAttribute("colspan")) || 1,
        down: Number(cell.getAttribute("rowspan")) || 1,
      })),
    );
  }
  return {
    rows,
    more: all.length - rows.length,
    caption: [oneLine(table.querySelector("caption")), around]
      .filter(Boolean)
      .join(" · "),
  };
}

function textOf(result) {
  if (filled(result.text)) return result.text;
  if (result.json !== undefined)
    return typeof result.json === "string"
      ? result.json
      : JSON.stringify(result.json, null, 2);
  return (
    [result.markdown, result.latex, result.html].find((form) => filled(form)) ??
    ""
  );
}

/** What is missing and how to get it, or "". */
function noteOf({ image, table, text, omitted }) {
  if (image?.notDrawn === "large")
    return "This picture is very large, so it is not drawn here. Download it to look at it.";
  if (image?.notDrawn)
    return "This picture can't be drawn here. Download it to look at it.";
  if (image) return "";
  if (omitted.some((form) => PICTURES.has(form)))
    return "This picture does not fit into the output limit of the cell. Save it to a file, for example with plt.savefig, and download it from Files.";
  if (omitted.length > 0 && !table && !text)
    return "This result does not fit into the output limit of the cell. Save it to a file and download it from Files.";
  return "";
}

/**
 * -> { image, table, text, note }: the picture or the table to show, else the
 * text. No output may take the page down, so a result that can't be read is
 * shown as its text.
 */
export function richResult(result) {
  if (result == null || typeof result !== "object")
    return {
      image: null,
      table: null,
      text: result == null ? "" : String(result),
      note: "",
    };
  try {
    const image = picture(result);
    const table = image ? null : tableOf(result.html);
    const text = textOf(result);
    const omitted = Array.isArray(result.omitted) ? result.omitted : [];
    return {
      image,
      table,
      text,
      note: noteOf({ image, table, text, omitted }),
    };
  } catch {
    const text = filled(result.text) ? result.text : "";
    return {
      image: null,
      table: null,
      text,
      note: text
        ? "Only the text of this result can be shown here."
        : "This result can't be shown here.",
    };
  }
}

/** False for a result in which there is nothing to see. */
export const showsSomething = ({ image, table, text, note }) =>
  Boolean(image || table || text || note);
