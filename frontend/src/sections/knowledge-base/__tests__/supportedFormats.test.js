import { describe, expect, it } from "vitest";
import {
  KB_SUPPORTED_ACCEPT,
  KB_SUPPORTED_FORMATS,
  KB_SUPPORTED_FORMATS_LABEL,
  KB_SUPPORTED_FORMATS_PROSE,
  KB_UNSUPPORTED_FILE_MESSAGE,
} from "../supportedFormats";

describe("Knowledge base supported formats", () => {
  it("includes PDF, DOCX, TXT, MD, and RTF in one shared definition", () => {
    expect(KB_SUPPORTED_FORMATS).toEqual(["PDF", "DOCX", "TXT", "MD", "RTF"]);
    expect(KB_SUPPORTED_FORMATS_LABEL).toBe("PDF, DOCX, TXT, MD, RTF");
    expect(KB_SUPPORTED_FORMATS_PROSE).toBe("PDF, DOCX, TXT, MD or RTF");
    expect(KB_UNSUPPORTED_FILE_MESSAGE).toContain("PDF, DOCX, TXT, MD, or RTF");

    const extensions = Object.values(KB_SUPPORTED_ACCEPT).flat();
    expect(extensions).toContain(".pdf");
    expect(extensions).toContain(".docx");
    expect(extensions).toContain(".txt");
    expect(extensions).toContain(".md");
    expect(extensions).toContain(".rtf");
  });
});
