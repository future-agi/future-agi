import { canBeDrawn } from "./drawingSize";
import { tableOf, textIn } from "./htmlTable";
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
const FORMS = [
  "text",
  "html",
  "markdown",
  "svg",
  "png",
  "jpeg",
  "latex",
  "json",
  "omitted",
];
/** HTML that runs as a page of its own: plotly and altair, a map of folium. */
const RUNS =
  /<script[\s>]|<iframe[^<>]*\ssrc(?:doc)?\s*=\s*["']?(?:https?:|&lt;|<)/i;
/** A model of scikit-learn has a script too, only to fold its text. */
const FOLDS = /["'\s]sk-top-container/;
/** The empty place of a bokeh chart. The chart itself is not sent. */
const PLACE = /\sdata-root-id\s*=/i;

/** Also for a result that came without any form that a sandbox passes on. */
const NOT_SENT =
  'This page can\'t show this result, for example because it is an interactive chart. Save it to a file in the code (plotly: fig.write_html("chart.html"), bokeh: bokeh.io.save(chart, "chart.html")) and download it from Files.';
const AS_A_PAGE =
  "This page can't show the interactive form of this result. Download it and open it in your browser. It may need an internet connection.";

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

/**
 * The interactive form as a file. The mark at its start says that it is UTF-8.
 * Its type is none that a browser opens: the page never becomes its address.
 */
function pageOf({ html }) {
  if (!filled(html) || !RUNS.test(html) || FOLDS.test(html)) return null;
  return {
    src: `data:application/octet-stream,${encodeURIComponent(`\uFEFF${html}`)}`,
    extension: "html",
  };
}

function textOf(result) {
  if (filled(result.text)) return result.text;
  if (result.json !== undefined)
    return typeof result.json === "string"
      ? result.json
      : JSON.stringify(result.json, null, 2);
  return (
    [result.markdown, result.latex].find((form) => filled(form)) ??
    (filled(result.html) ? textIn(result.html) : "")
  );
}

/** What is missing and how to get it, or "". */
function noteOf({ image, table, text, page, omitted, wasSent }) {
  if (image) return "";
  if (page) return AS_A_PAGE;
  if (!wasSent) return NOT_SENT;
  if (omitted.some((form) => PICTURES.has(form)))
    return "This picture does not fit into the output limit of the cell. Save it to a file, for example with plt.savefig, and download it from Files.";
  if (omitted.length > 0 && !table && !text)
    return "This result does not fit into the output limit of the cell. Save it to a file and download it from Files.";
  if (omitted.includes("html") && !table)
    return "Only the text of this result fits into the output limit of the cell. Save it to a file and download it from Files.";
  return "";
}

/**
 * -> { image, table, text, page, note }: the picture or the table to show, else
 * the text, and a file with what only a page of its own can show. No output may
 * take this page down, so a result that can't be read is shown as its text.
 */
export function richResult(result) {
  if (result == null || typeof result !== "object")
    return {
      image: null,
      table: null,
      page: null,
      text: result == null ? "" : String(result),
      note: "",
    };
  try {
    const image = picture(result);
    const table = image ? null : tableOf(result.html);
    const text = textOf(result);
    const page = image ? null : pageOf(result);
    const omitted = Array.isArray(result.omitted) ? result.omitted : [];
    const wasSent =
      FORMS.some((form) => result[form] !== undefined) &&
      !(filled(result.html) && PLACE.test(result.html));
    return {
      image,
      table,
      text,
      page,
      note: noteOf({ image, table, text, page, omitted, wasSent }),
    };
  } catch {
    const text = filled(result.text) ? result.text : "";
    return {
      image: null,
      table: null,
      page: null,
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
