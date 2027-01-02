import { MEDIA_TYPES } from "../Versions/versionedCellEdit";
import {
  extractFilenameFromDataURL,
  getFileType,
  getFileTypeFromMime,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/common";
import { APP_CONSTANTS } from "src/utils/constants";

// Computed columns show results; their cells are not hand-edited in place.
const COMPUTED_ORIGINS = [
  "run_prompt",
  "evaluation",
  "optimization",
  "optimisation",
  "optimisation_evaluation",
  "annotation_label",
  "retrieval",
  "vector_db",
  "extracted_entities",
  "extracted_json",
  "python_code",
  "classification",
  "api_call",
  "conditional",
  "evaluation_reason",
  "experiment",
  "experiment_evaluation",
  "expression",
];

/**
 * Whether a grid double-click opens a media editor (EditImageZoom,
 * EditImages, EditFile, AudioWaveformModal, EditPersona): every media type
 * on a user column, never the selection column (integration C1).
 */
export function opensMediaEditor(event, { selectionColumnId } = {}) {
  const dataType = event?.colDef?.context?.dataType ?? event?.colDef?.dataType;
  const originType =
    event?.colDef?.context?.originType ?? event?.colDef?.originType;
  const colId = event?.column?.colId;
  return (
    MEDIA_TYPES.includes(dataType) &&
    colId !== selectionColumnId &&
    !COMPUTED_ORIGINS.includes(originType)
  );
}

/**
 * Whether a grid double-click opens the text sheet: on a phone, an editable
 * user text cell (the grid's popup editor does not fit at 390 px).
 */
export function opensTextSheet(event, { phone, selectionColumnId } = {}) {
  const colDef = event?.colDef;
  return Boolean(
    phone &&
      colDef?.cellEditor === "TextCellEditor" &&
      colDef?.editable &&
      event?.column?.colId !== selectionColumnId &&
      !COMPUTED_ORIGINS.includes(
        colDef?.context?.originType ?? colDef?.originType,
      ),
  );
}

/**
 * The name of the cell a text editor edits, as the grid shows it and the
 * phone sheet names it: "Row 3 · question". Without a row number it is
 * "Edit <column>", and "Edit value" when the column has no name either.
 */
export function textSheetTitle(params) {
  const order = params?.data?.order;
  const rowNumber = Number.isFinite(order) ? order + 1 : null;
  const columnName =
    params?.colDef?.headerName ||
    (params?.colDef?.context?.col ?? params?.colDef?.col)?.name;
  if (rowNumber && columnName) return `Row ${rowNumber} · ${columnName}`;
  return columnName ? `Edit ${columnName}` : "Edit value";
}

export function opensTextSheetFromKey(cell, key, phone) {
  return (
    (key === "Enter" || key === "F2") &&
    // Only a loaded datapoint row: not a loading stub or a pinned summary row.
    Boolean(cell?.data?.row_id) &&
    !cell?.node?.rowPinned &&
    // Some non-text columns (e.g. float) also use TextCellEditor as a fallback.
    (cell.colDef?.context?.dataType ?? cell.colDef?.dataType) === "text" &&
    opensTextSheet(cell, {
      phone,
      selectionColumnId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN,
    })
  );
}

export function handleDatasetCellKeyDown(
  event,
  { phone, isViewerRole, versioned, openCellEditor, openRowFromGrid },
) {
  const key = event.event?.key;
  if (!isViewerRole && opensTextSheetFromKey(event, key, phone)) {
    openCellEditor(event);
    return;
  }
  if (!versioned || key !== "Enter") return;
  const id = event.data?.row_id;
  if (id && !event.data?.__pending) openRowFromGrid(id);
}

/**
 * Review 2 (S5): the name and type EditFile shows for a document cell's
 * value — a URL's last path part and extension, or an uploaded file's
 * `name=` and MIME type when it is a `data:` URL (a pending edit) — the
 * rule FileCellRenderer shows in the cell. Empty strings without a value.
 * @returns {{fileName: string, fileType: string}}
 */
export function documentMetaOf(value) {
  if (typeof value !== "string" || !value)
    return { fileName: "", fileType: "" };
  if (value.startsWith("data:"))
    return {
      fileName: extractFilenameFromDataURL(value) ?? "",
      fileType: getFileType(
        getFileTypeFromMime(value.match(/^data:([^;,]+)/)?.[1] ?? ""),
      ),
    };
  const clean = value.split(/[?#]/)[0];
  const last = clean.split("/").pop() || clean;
  const decoded = safeDecode(last);
  const ext = decoded.includes(".") ? decoded.split(".").pop() : "";
  return {
    fileName: decoded || value,
    fileType: getFileType(ext),
  };
}

const IMAGE_TYPE_LABELS = {
  png: "PNG",
  jpeg: "JPEG",
  jpg: "JPEG",
  gif: "GIF",
  webp: "WebP",
  bmp: "BMP",
  "x-ms-bmp": "BMP",
  svg: "SVG",
  "svg+xml": "SVG",
  tif: "TIFF",
  tiff: "TIFF",
  avif: "AVIF",
};

/** "PNG" for `png`, `image/png`'s subtype or a `.png` extension; else "". */
export const imageTypeLabel = (subtypeOrExtension) =>
  IMAGE_TYPE_LABELS[String(subtypeOrExtension ?? "").toLowerCase()] ?? "";

const safeDecode = (text) => {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
};

// A storage key, not a name a person gave the file: a UUID (the key
// uploads are stored under) or a long hex digest, with or without an
// extension.
const STORAGE_KEY_NAME =
  /^(?:[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}|[0-9a-f]{32,})(?:\.[a-z0-9]+)?$/i;

/** True for a file name that is only a storage key (a UUID or a digest). */
export const isStorageKeyName = (name) =>
  typeof name === "string" && STORAGE_KEY_NAME.test(name.trim());

const NAME_KEYS = ["file_name", "fileName", "original_name", "name"];

const nameIn = (source) => {
  if (!source || typeof source !== "object") return "";
  for (const key of NAME_KEYS) {
    const v = source[key];
    if (typeof v === "string" && v.trim() && !isStorageKeyName(v))
      return v.trim();
  }
  return "";
};

/**
 * The file name the dataset stores with a cell's media (its cell's
 * `metadata` or `value_infos`), when it has one; else "". A storage key
 * is not a name.
 */
export const storedFileName = (params) => {
  const key = params?.column?.colId ?? params?.colDef?.field;
  const cell = key ? params?.data?.[key] : null;
  if (!cell || typeof cell !== "object") return "";
  return nameIn(cell.metadata) || nameIn(cell.value_infos) || nameIn(cell);
};

/**
 * The name the image dialog shows for the cell's own image: its original
 * file name when it has one, else "<column> image" (the column alone when
 * its name already says image, as "image" or "Product images"), else "Image".
 */
export const imageDisplayName = (meta, columnName) => {
  if (meta?.name) return meta.name;
  const column = typeof columnName === "string" ? columnName.trim() : "";
  if (!column) return "Image";
  return /images?$/i.test(column) ? column : `${column} image`;
};

/**
 * The size in bytes of an image the page has already loaded from `url`, as
 * the browser's resource timing reports it; null when it is not known (not
 * loaded yet, or a server that does not share it).
 */
export const loadedImageBytes = (url, view = globalThis) => {
  if (typeof url !== "string" || !url || url.startsWith("data:")) return null;
  const perf = view?.performance;
  if (typeof perf?.getEntriesByName !== "function") return null;
  try {
    const href = new URL(url, view.location?.href).href;
    const entries = perf.getEntriesByName(href);
    for (let i = entries.length - 1; i >= 0; i -= 1) {
      const bytes = entries[i]?.decodedBodySize || entries[i]?.encodedBodySize;
      if (Number.isFinite(bytes) && bytes > 0) return bytes;
    }
  } catch {
    // Not a URL the browser can resolve: the size is left out.
  }
  return null;
};

/**
 * What the dialog says about the cell's own image: a file name (from a
 * link's path or a `data:` URL's `name=`, left empty when it is only a
 * storage key), its type and, for a `data:` URL, its size in bytes. The
 * stored URL or data itself is not part of it.
 * @returns {{name: string, type: string, bytes: number|null}}
 */
export const imageMetaOf = (value) => {
  if (typeof value !== "string" || !value)
    return { name: "", type: "", bytes: null };
  if (value.startsWith("data:")) {
    const comma = value.indexOf(",");
    const head = comma === -1 ? value : value.slice(0, comma);
    const mime = /^data:([^;,]+)/.exec(head)?.[1] ?? "";
    const subtype = mime.split("/")[1] ?? "";
    const nameMatch = /;name=([^;,]+)/.exec(head);
    let bytes = null;
    if (comma !== -1 && /;base64$/i.test(head)) {
      const length = value.length - comma - 1;
      const pad = value.endsWith("==") ? 2 : value.endsWith("=") ? 1 : 0;
      bytes = Math.max(0, Math.floor((length * 3) / 4) - pad);
    }
    const name = nameMatch ? safeDecode(nameMatch[1]) : "";
    return {
      name: isStorageKeyName(name) ? "" : name,
      type: imageTypeLabel(subtype),
      bytes,
    };
  }
  // A link: its last path part, without a query or fragment.
  const last = value.split(/[?#]/)[0].split("/").pop() || "";
  const name = safeDecode(last);
  const extension = name.includes(".") ? name.split(".").pop() : "";
  return {
    name: isStorageKeyName(name) ? "" : name,
    type: imageTypeLabel(extension),
    bytes: null,
  };
};
