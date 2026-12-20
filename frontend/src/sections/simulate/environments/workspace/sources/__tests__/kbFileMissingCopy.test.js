import { describe, it, expect } from "vitest";
import { KB_FILE_MISSING_COPY } from "../sources.constants";

describe("KB_FILE_MISSING_COPY", () => {
  it("names a single unreadable uploaded file", () => {
    const msg = KB_FILE_MISSING_COPY.message([], {
      error: "source_content_unavailable",
      details: {
        source_id: "src_1",
        file_name: "refund-policy.pdf",
        unreadable_files: [
          { source_id: "src_1", file_name: "refund-policy.pdf" },
        ],
      },
    });
    expect(msg).toBe(
      "We couldn't read refund-policy.pdf. Remove it or upload it again.",
    );
  });

  it("names multiple unreadable uploaded files", () => {
    const msg = KB_FILE_MISSING_COPY.message([], {
      error: "source_content_unavailable",
      details: {
        source_id: "src_1",
        file_name: "refund-policy.pdf",
        unreadable_files: [
          { source_id: "src_1", file_name: "refund-policy.pdf" },
          { source_id: "src_2", file_name: "terms.docx" },
        ],
      },
    });
    expect(msg).toBe(
      "We couldn't read refund-policy.pdf, terms.docx. Remove them or upload them again.",
    );
  });

  it("preserves Knowledge base copy when kb_id is present", () => {
    const msg = KB_FILE_MISSING_COPY.message(
      [{ selection: { kb_id: "kb-1" }, name: "Policy KB" }],
      {
        error: "source_content_unavailable",
        details: { kb_id: "kb-1", file_id: "f-1", file_name: "Refunds.docx" },
      },
    );
    expect(msg).toBe(
      "Couldn't read Refunds.docx from Policy KB. Upload it again in the Knowledge base, or pick another file.",
    );
  });

  it("names unreadable uploaded files even when Knowledge base items are also attached", () => {
    const msg = KB_FILE_MISSING_COPY.message(
      [{ selection: { kb_id: "kb-1" }, name: "Policy KB" }],
      {
        error: "source_content_unavailable",
        details: {
          source_id: "src_1",
          file_name: "refund-policy.pdf",
          unreadable_files: [
            { source_id: "src_1", file_name: "refund-policy.pdf" },
          ],
        },
      },
    );
    expect(msg).toBe(
      "We couldn't read refund-policy.pdf. Remove it or upload it again.",
    );
  });
});
