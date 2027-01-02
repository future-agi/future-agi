import _ from "lodash";

export const getFileTypeFromMime = (mimeType) => {
  const mimeMap = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
      "docx",
    "application/msword": "doc",
    "text/plain": "txt",
  };
  return mimeMap[mimeType] || "file";
};

export const getExtensionFromMime = (mimeType) => {
  const mimeMap = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
      "docx",
    "application/msword": "doc",
    "text/plain": "txt",
  };
  return mimeMap[mimeType] || "file";
};

export const extractFilenameFromDataURL = (dataURL) => {
  try {
    // Try to extract filename from data URL if it contains name parameter
    const nameMatch = dataURL.match(/name=([^;,]+)/);
    if (nameMatch) {
      return decodeURIComponent(nameMatch[1]);
    }

    // If no name parameter, generate from MIME type
    const mimeMatch = dataURL.match(/data:([^;]+)/);
    if (mimeMatch) {
      const mimeType = mimeMatch[1];
      const extension = getExtensionFromMime(mimeType);
      return `document.${extension}`;
    }

    return "document";
  } catch (error) {
    return "document";
  }
};

export const MAX_DOCUMENT_FILE_SIZE = 10 * 1024 * 1024; // 10 MB

export const ALLOWED_DOCUMENT_MIME_TYPES = [
  "application/pdf",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/msword",
  "text/plain",
];

const DOCUMENT_EXTENSION_RE = /\.(pdf|docx|doc|txt)$/i;

const EXT_TO_DOCUMENT_MIME = {
  pdf: "application/pdf",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  doc: "application/msword",
  txt: "text/plain",
};

export const isAllowedDocumentFile = (file) => {
  if (!file) return false;
  const mime = String(file.type || "").toLowerCase();
  if (ALLOWED_DOCUMENT_MIME_TYPES.includes(mime)) {
    return true;
  }
  if (!mime || mime === "application/octet-stream") {
    return DOCUMENT_EXTENSION_RE.test(String(file.name || ""));
  }
  return false;
};

/**
 * Rewrite an empty or `application/octet-stream` data URI MIME prefix using
 * the allowed document extension so backend storage accepts files whose
 * browser `file.type` was missing or generic.
 */
export const normalizeDocumentDataUrl = (dataUrl, fileName = "") => {
  if (typeof dataUrl !== "string" || !dataUrl.startsWith("data:")) {
    return dataUrl;
  }
  const commaIdx = dataUrl.indexOf(",");
  if (commaIdx === -1) return dataUrl;
  const header = dataUrl.slice(0, commaIdx);
  const body = dataUrl.slice(commaIdx + 1);
  const afterScheme = header.slice(5);
  const semiIdx = afterScheme.indexOf(";");
  const mime = (semiIdx === -1 ? afterScheme : afterScheme.slice(0, semiIdx))
    .trim()
    .toLowerCase();
  if (mime && mime !== "application/octet-stream") {
    return dataUrl;
  }
  const extMatch = /\.([a-z0-9]+)$/i.exec(String(fileName || "").trim());
  const inferred = extMatch
    ? EXT_TO_DOCUMENT_MIME[extMatch[1].toLowerCase()]
    : "";
  if (!inferred) return dataUrl;
  const paramsPart = semiIdx === -1 ? "" : afterScheme.slice(semiIdx);
  return `data:${inferred}${paramsPart},${body}`;
};

export const storedDocumentNameOf = (valueInfos) => {
  const raw = valueInfos?.document_name ?? valueInfos?.documentName ?? "";
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed || trimmed.startsWith("data:")) return "";
  return trimmed;
};

export const legacyDocumentMimeOf = (valueInfos) => {
  const raw = valueInfos?.document_name ?? valueInfos?.documentName ?? "";
  if (typeof raw !== "string") return "";
  const match = raw.match(/^data:([^;,]+)/i);
  return match ? match[1].trim().toLowerCase() : "";
};

const PREVIEWABLE_DATA_MIMES = new Set([
  "application/pdf",
  "text/plain",
  "application/msword",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
]);

/**
 * Convert a safe document data: URL (PDF/TXT/DOC/DOCX) into a revocable blob:
 * URL so PdfPreviewDrawer (whose safeDocumentUrl only allows http/https/blob)
 * can preview pending/staged uploads. Never converts active HTML/SVG payloads.
 */
export const toPreviewableDocumentUrl = (value) => {
  if (typeof value !== "string" || !value.startsWith("data:")) return "";
  const commaIdx = value.indexOf(",");
  if (commaIdx === -1) return "";
  const header = value.slice(0, commaIdx);
  const body = value.slice(commaIdx + 1);
  const mime = (header.match(/^data:([^;,]+)/i)?.[1] ?? "")
    .trim()
    .toLowerCase();
  if (!PREVIEWABLE_DATA_MIMES.has(mime)) return "";
  try {
    let bytes;
    if (/;base64$/i.test(header)) {
      const binary = atob(body);
      bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) {
        bytes[i] = binary.charCodeAt(i);
      }
    } else {
      bytes = new TextEncoder().encode(decodeURIComponent(body));
    }
    const blob = new Blob([bytes], { type: mime });
    return URL.createObjectURL(blob);
  } catch {
    return "";
  }
};

export const acceptedFilesForDataset = ["docx", "doc", "pdf", "txt"];

export const getFileType = (value) => {
  const normalized = _.toLower(value);
  if (acceptedFilesForDataset.includes(normalized)) {
    return normalized;
  } else {
    return "pdf";
  }
};
