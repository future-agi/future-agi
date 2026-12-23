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

const filled = (value) => typeof value === "string" && value.length > 0;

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
  if (filled(result.svg))
    return {
      src: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(result.svg)}`,
      extension: "svg",
    };
  return null;
}

/** The text of a table's cells, or null when the HTML isn't just one table. */
export function tableOf(html) {
  if (!filled(html) || typeof DOMParser === "undefined") return null;
  // A parsed document is inert: no script runs and nothing is loaded.
  const body = new DOMParser().parseFromString(html, "text/html").body;
  const tables = body.querySelectorAll("table");
  if (tables.length !== 1) return null;
  const all = [...tables[0].querySelectorAll("tr")].map((row) =>
    [...row.children].map((cell) => ({
      text: cell.textContent.trim(),
      head: cell.tagName === "TH",
      span: Number(cell.getAttribute("colspan")) || 1,
      down: Number(cell.getAttribute("rowspan")) || 1,
    })),
  );
  const widest = Math.max(0, ...all.map((row) => row.length));
  if (all.length < 2 || widest === 0 || widest > TABLE_COLUMNS) return null;
  // Under the table pandas says how large it is ("120 rows × 4 columns").
  const caption = [...body.querySelectorAll("p")]
    .map((line) => line.textContent.trim())
    .filter(Boolean)
    .join(" ");
  return {
    rows: all.slice(0, TABLE_ROWS),
    more: Math.max(0, all.length - TABLE_ROWS),
    caption,
  };
}

function textOf(result) {
  if (filled(result.text)) return result.text;
  if (result.json !== undefined) {
    if (typeof result.json === "string") return result.json;
    try {
      return JSON.stringify(result.json, null, 2);
    } catch {
      return String(result.json);
    }
  }
  return (
    [result.markdown, result.latex, result.html].find((form) => filled(form)) ??
    ""
  );
}

const PICTURES = new Set(["png", "jpeg", "svg"]);

/** -> { image?, table?, text, omitted } where `omitted` says what is missing. */
export function richResult(result) {
  if (result == null || typeof result !== "object")
    return { text: result == null ? "" : String(result), omitted: "" };
  const image = picture(result);
  const omitted = Array.isArray(result.omitted) ? result.omitted : [];
  return {
    image,
    table: image ? null : tableOf(result.html),
    text: textOf(result),
    omitted:
      !image && omitted.some((form) => PICTURES.has(form))
        ? "This picture is too large to show here. Save it to a file, for example with plt.savefig, and download it from Files."
        : "",
  };
}
