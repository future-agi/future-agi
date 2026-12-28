import { canBeDrawn } from "./drawingSize";
import { isOnlyCode, tableOf, textIn } from "./htmlTable";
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
/** HTML that brings the library which draws it. */
const BRINGS_IT =
  /<script[^<>]*\ssrc\s*=|<iframe[^<>]*\ssrcdoc\s*=|createElement\(\s*["']script|\bimport\b[^;]{0,300}["']https?:|plotly\.js v\d/i;
const PLOTLY = 'plotly: fig.write_html("chart.html")';
const BOKEH =
  'bokeh: import bokeh.io; bokeh.io.save(chart, "chart.html"), holoviews: hv.save(chart, "chart.html")';
/** The empty place of a bokeh chart. Its script comes with it, or not at all. */
const PLACE = /\sdata-root-id\s*=/i;
/** Scripts for a library that a notebook has loaded before, and how to save. */
const LIBRARIES = [
  [/\brequire\s*\(\s*\[\s*["']plotly|\bPlotly\.(?:newPlot|react)\b/, PLOTLY],
  [/\bBokeh\.embed\b/, BOKEH],
  [/\brequire\s*\(\s*\[/, ""],
];
/** The mark of bokeh while its library loads, which never happens here. */
const LOADS = /\bbk-notebook-logo\b/;
/** The text of an object that has no text of its own. */
const NAME_ONLY = /^<[\w.]+(?: object(?: at 0x[\da-f]+)?| at 0x[\da-f]+)>$/i;
const WORDS = /[\p{L}\p{N}]/u;
/** One picture that stands in the HTML itself, and nothing else. */
const ONE_PICTURE =
  /^\s*<img\s(?:[^<>]*\s)?src\s*=\s*["']data:image\/(png|jpe?g);base64,([^"']+)["'][^<>]*>\s*(?:<\/img>\s*)?$/i;
/** A frame, picture or recording that is read from somewhere else. */
const FROM =
  /<(?:iframe|img|video|audio|source|embed)\s(?:[^<>]*\s)?src\s*=\s*["']?([^"'<>\s]+)/i;
const HAS_ADDRESS = /^(?:[a-z][a-z\d+.-]*:|\/\/|#)/i;

const TO_A_FILE = "Save it to a file in the code";
const saveIt = (how) =>
  `${TO_A_FILE}${how ? ` (${how})` : ""} and download it from Files.`;
/** Also for a result that came without any form that a sandbox passes on. */
const NOT_SENT = `This page can't show this result, for example because it is an interactive chart. ${saveIt(`${PLOTLY}, ${BOKEH}`)}`;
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

/** A picture in the HTML, for example of a chart that the code has drawn itself. */
function pictureIn(html) {
  const [, type, data] = ONE_PICTURE.exec(html) ?? [];
  if (!type) return null;
  return picture({ [type.toLowerCase() === "png" ? "png" : "jpeg"]: data });
}

/** How to save the chart whose library is missing, or null when none is. */
function adviceFor(html) {
  if (BRINGS_IT.test(html)) return null;
  if (PLACE.test(html)) return BOKEH;
  if (!/<script[\s>]/i.test(html)) return null;
  return LIBRARIES.find(([known]) => known.test(html))?.[1] ?? null;
}

/** The file of the sandbox that the HTML shows, or "". */
function fileIn(html) {
  const path = FROM.exec(html)?.[1] ?? "";
  if (!path || HAS_ADDRESS.test(path)) return "";
  return path.length > 120 ? `${path.slice(0, 120)}…` : path;
}

/**
 * The interactive form as a file. The mark at its start says that it is UTF-8.
 * Its type is none that a browser opens: the page never becomes its address.
 */
function pageOf(html) {
  if (!RUNS.test(html) || FOLDS.test(html)) return null;
  return {
    src: `data:application/octet-stream,${encodeURIComponent(`\uFEFF${html}`)}`,
    extension: "html",
  };
}

/** The words of a result. `html` is empty where its words belong to a chart. */
function textOf(result, html) {
  // The name of an object says less than what it shows.
  if (
    filled(result.text) &&
    !(filled(result.html) && NAME_ONLY.test(result.text))
  )
    return result.text;
  if (result.json !== undefined)
    return typeof result.json === "string"
      ? result.json
      : JSON.stringify(result.json, null, 2);
  const words =
    [result.markdown, result.latex].find((form) => filled(form)) ??
    textIn(html);
  return WORDS.test(words) ? words : "";
}

/** `piece`: 2 when the note names the library, 1 when it can't. */
const aPiece = (note, piece = 1) => ({ note, piece });

/** What is missing and how to get it -> { note, piece }. */
function noteOf({ html, table, text, page, advice, omitted, wasSent }) {
  if (page) return { note: AS_A_PAGE };
  if (advice !== null)
    return aPiece(
      `This page can't show this interactive chart. ${saveIt(advice)}`,
      advice ? 2 : 1,
    );
  if (!wasSent) return aPiece(NOT_SENT);
  if (omitted.some((form) => PICTURES.has(form)))
    return {
      note: "This picture does not fit into the output limit of the cell. Save it to a file, for example with plt.savefig, and download it from Files.",
    };
  if (omitted.length > 0 && !table && !text)
    return aPiece(
      "This result does not fit into the output limit of the cell. Save it to a file and download it from Files.",
    );
  if (omitted.includes("html") && !table)
    return {
      note: "Only the text of this result fits into the output limit of the cell. Save it to a file and download it from Files.",
    };
  if (table) return {};
  const file = fileIn(html);
  if (file)
    return {
      note: `This page can't show ${file}, which this result is made of. It is a file in the sandbox: download it from Files.`,
    };
  return html && !text
    ? aPiece(`This page can't show this result. ${saveIt("")}`)
    : {};
}

const resultOf = (shown) => ({
  image: null,
  table: null,
  page: null,
  text: "",
  note: "",
  piece: 0,
  ...shown,
});

/**
 * -> { image, table, text, page, note, piece }: the picture or the table to
 * show, else the text, and a file with what only a page of its own can show.
 * `piece` is not 0 when the note is about a chart that may come in several
 * results. No output may take this page down, so a result that can't be read is
 * shown as its text.
 */
export function richResult(result) {
  if (result == null || typeof result !== "object")
    return resultOf({ text: result == null ? "" : String(result) });
  try {
    const given = filled(result.html) ? result.html : "";
    const image = picture(result) ?? pictureIn(given);
    if (image) return resultOf({ image, text: textOf(result, "") });
    // Libraries send a piece ahead that only prepares a notebook.
    const html = LOADS.test(given) || isOnlyCode(given) ? "" : given;
    const table = tableOf(html);
    const advice = table ? null : adviceFor(html);
    const page = advice === null ? pageOf(html) : null;
    const isWords = !table && !page && advice === null;
    const text = textOf(result, isWords ? html : "");
    const omitted = Array.isArray(result.omitted) ? result.omitted : [];
    const wasSent = FORMS.some((form) => result[form] !== undefined);
    return resultOf({
      table,
      text,
      page,
      ...noteOf({ html, table, text, page, advice, omitted, wasSent }),
    });
  } catch {
    const text = filled(result.text) ? result.text : "";
    return resultOf({
      text,
      note: text
        ? "Only the text of this result can be shown here."
        : "This result can't be shown here.",
    });
  }
}

/** False for a result in which there is nothing to see. */
export const showsSomething = ({ image, table, text, note }) =>
  Boolean(image || table || text || note);
