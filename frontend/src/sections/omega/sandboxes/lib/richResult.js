import { canBeDrawn } from "./drawingSize";
import { tableOf } from "./htmlTable";
import { pixelsOf } from "./pictureSize";

/**
 * What to show for one result of a Python cell. A result carries the same
 * value in several forms (a chart as PNG and as text, a table as HTML and as
 * text). Everything in it was written by code in the sandbox, so none of it is
 * ever put into the page as markup: pictures are only image sources, and of an
 * HTML table only the text of its cells is taken.
 */
const BASE64 = /^[A-Za-z0-9+/=\s]+$/;
// A chart for print has about 20 million.
const MOST_PIXELS = 40_000_000;
// One with more is only offered as a file.
const DRAWN_PIXELS = 100_000_000;
const PICTURES = new Set(["png", "jpeg", "svg"]);

const filled = (value) => typeof value === "string" && value.length > 0;

/**
 * The page waits while it draws a picture. For a PNG or JPEG its size tells
 * that this is short; an SVG doesn't say. `ask` is true for a picture that is
 * drawn only after a press on its button, `fileOnly` for one that is too much
 * for the page and can only be downloaded.
 */
function picture(result) {
  for (const [form, type, extension] of [
    ["png", "image/png", "png"],
    ["jpeg", "image/jpeg", "jpg"],
  ]) {
    if (filled(result[form]) && BASE64.test(result[form])) {
      const data = result[form].replace(/\s/g, "");
      const pixels = pixelsOf(data);
      return {
        src: `data:${type};base64,${data}`,
        extension,
        ask: pixels === null || pixels > MOST_PIXELS,
        fileOnly: pixels === null || pixels > DRAWN_PIXELS,
      };
    }
  }
  // As an image source an SVG can't run scripts or load anything.
  if (filled(result.svg))
    return {
      src: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(result.svg)}`,
      extension: "svg",
      ask: true,
      fileOnly: !canBeDrawn(result.svg),
    };
  return null;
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
