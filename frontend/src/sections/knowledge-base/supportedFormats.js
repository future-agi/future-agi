export const KB_SUPPORTED_FORMATS = Object.freeze([
  "PDF",
  "DOCX",
  "TXT",
  "MD",
  "RTF",
]);

export const KB_SUPPORTED_FORMAT_LABELS = KB_SUPPORTED_FORMATS;

export const KB_SUPPORTED_FORMATS_LABEL = KB_SUPPORTED_FORMATS.join(", ");

export const KB_SUPPORTED_FORMATS_LIST = KB_SUPPORTED_FORMATS_LABEL;

export const KB_SUPPORTED_FORMATS_PROSE = `${KB_SUPPORTED_FORMATS.slice(0, -1).join(", ")} or ${KB_SUPPORTED_FORMATS[KB_SUPPORTED_FORMATS.length - 1]}`;

export const KB_ONBOARDING_FORMATS_COPY =
  `${KB_SUPPORTED_FORMATS_PROSE}, here or with the SDK.`;

export const KB_UPLOADER_FORMATS_COPY = `File formats supported: ${KB_SUPPORTED_FORMATS_LIST}`;

export const KB_UNSUPPORTED_FILE_MESSAGE =
  "Unsupported file type. Please upload a PDF, DOCX, TXT, MD, or RTF file.";

export const KB_SUPPORTED_ACCEPT = Object.freeze({
  "application/pdf": [".pdf"],
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": [
    ".docx",
  ],
  "text/plain": [".txt"],
  "text/markdown": [".md"],
  "text/rtf": [".rtf"],
  "application/rtf": [".rtf"],
});
