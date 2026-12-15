export const KB_SUPPORTED_FORMATS = Object.freeze([
  "PDF",
  "DOCX",
  "TXT",
  "MD",
  "RTF",
]);

export const KB_SUPPORTED_FORMATS_LABEL = KB_SUPPORTED_FORMATS.join(", ");

export const KB_SUPPORTED_FORMATS_PROSE = `${KB_SUPPORTED_FORMATS.slice(0, -1).join(", ")} or ${KB_SUPPORTED_FORMATS[KB_SUPPORTED_FORMATS.length - 1]}`;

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

export const KB_UNSUPPORTED_FILE_MESSAGE = `Unsupported file type. Please upload a ${KB_SUPPORTED_FORMATS_PROSE} file.`;
