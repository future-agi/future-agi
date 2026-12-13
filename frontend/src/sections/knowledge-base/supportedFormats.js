export const KB_SUPPORTED_FORMAT_LABELS = ["PDF", "DOCX", "TXT", "MD", "RTF"];

export const KB_SUPPORTED_FORMATS_LIST = KB_SUPPORTED_FORMAT_LABELS.join(", ");

export const KB_ONBOARDING_FORMATS_COPY =
  "PDF, DOCX, TXT, MD or RTF, here or with the SDK.";

export const KB_UPLOADER_FORMATS_COPY = `File formats supported: ${KB_SUPPORTED_FORMATS_LIST}`;

export const KB_UNSUPPORTED_FILE_MESSAGE =
  "Unsupported file type. Please upload a PDF, DOCX, TXT, MD, or RTF file.";

export const KB_SUPPORTED_ACCEPT = {
  "application/pdf": [".pdf"],
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document": [
    ".docx",
  ],
  "text/plain": [".txt"],
  "text/markdown": [".md"],
  "text/rtf": [".rtf"],
  "application/rtf": [".rtf"],
};
