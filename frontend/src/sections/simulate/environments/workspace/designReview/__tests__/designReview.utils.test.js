import { describe, expect, it } from "vitest";
import {
  RESOLVABLE_CODES,
  approveBlockedBy,
  removedItems,
  sourceLabel,
  sourceRows,
} from "../designReview.utils";
import { AGENT_TOOL_SOURCES, sourceWords } from "../designReview.constants";

describe("where a reviewed item came from", () => {
  it("says a hosted agent's tools come from its settings, not its code", () => {
    expect(sourceLabel("agent_settings")).toBe("From the agent's settings");
    expect(sourceWords(sourceLabel("agent_settings"))).toBe(
      "from the agent's settings",
    );
    expect(sourceLabel("agent_code")).toBe("From the agent's code");
  });

  it("treats a tool from the agent's settings as one the agent still calls", () => {
    expect(AGENT_TOOL_SOURCES.has("agent_settings")).toBe(true);
    expect(AGENT_TOOL_SOURCES.has("agent_code")).toBe(true);
    expect(AGENT_TOOL_SOURCES.has("your_change")).toBe(false);
  });
});

describe("removed items", () => {
  it("lists each removal with the change that undoes it, in the order removed", () => {
    const review = {
      tools: [{ id: "t1", name: "lookup_order", removed: true }],
      rules: [{ id: "r1", text: "Greet the caller." }],
      use_cases: [{ id: "u1", text: "Check an order.", removed: true }],
      edits: [
        { edit_id: "e1", op: "remove", kind: "use_case", id: "u1" },
        { edit_id: "e2", op: "edit", kind: "rule", id: "r1", text: "Hi." },
        { edit_id: "e3", op: "remove", kind: "tool", id: "t1" },
        { edit_id: "e4", op: "remove", kind: "tool", id: "gone" },
      ],
    };
    expect(removedItems(review)).toEqual([
      { editId: "e1", kind: "use_case", id: "u1", label: "Check an order." },
      { editId: "e3", kind: "tool", id: "t1", label: "lookup_order" },
    ]);
  });
});

describe("source read failures", () => {
  const items = [
    {
      key: "document:11111111-2222-3333-4444-555555555555",
      kind: "document",
      name: "policy.pdf",
    },
  ];

  it.each([
    "source_read_timed_out",
    "source_text_unstorable",
    "source_request_invalid",
    "source_processor_invalid",
    "source_snapshot_invalid",
  ])("marks rows failed and blocks Approve for %s", (code) => {
    const sourceReview = {
      state: "needs_repair",
      draft_digest: null,
      preview: {
        diagnostics: [{ code, severity: "blocking", span: {} }],
      },
    };
    expect(sourceRows(items, sourceReview).map((row) => row.status)).toEqual([
      "failed",
    ]);
    expect(approveBlockedBy({ sourceReview })).toBe("sourceFailed");
  });

  it.each([...RESOLVABLE_CODES])(
    "keeps %s as a resolvable choice rather than a read failure",
    (code) => {
      const sourceReview = {
        state: "needs_repair",
        draft_digest: "sha256:abc",
        preview: {
          diagnostics: [{ code, severity: "blocking", span: {} }],
        },
      };
      expect(sourceRows(items, sourceReview).map((row) => row.status)).toEqual([
        "read",
      ]);
      expect(
        approveBlockedBy({ sourceReview, acceptable: { ready: false } }),
      ).toBe("sourceChoices");
    },
  );
});
