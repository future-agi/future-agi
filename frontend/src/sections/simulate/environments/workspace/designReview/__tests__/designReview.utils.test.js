import { describe, expect, it } from "vitest";
import {
  RESOLVABLE_CODES,
  approveBlockedBy,
  canRetrySources,
  isApplyingSourceReview,
  isFailureDiagnostic,
  removedItems,
  resolveDesignReviewState,
  resolveSourceReviewState,
  sourceLabel,
  sourceRows,
  sourcesFailed,
  withReviewHeaderStatus,
} from "../designReview.utils";
import {
  AGENT_TOOL_SOURCES,
  REVIEW_COPY,
  REVIEW_STATUS,
  sourceWords,
} from "../designReview.constants";
import { ENV_STATUS } from "../../../myEnvironments.constants";
import { sourceDiagnosticMessage } from "../../sources/importSourceReview";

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

describe("source failure classification and diagnostic messages", () => {
  it("prefers backend sanitized message and falls back to specific code messages", () => {
    expect(
      sourceDiagnosticMessage({
        code: "source_parse_failed",
        message: "This PDF is password-protected and can't be read.",
      }),
    ).toBe("This PDF is password-protected and can't be read.");
    expect(
      sourceDiagnosticMessage({ code: "source_processor_unavailable" }),
    ).toMatch(/unavailable right now/i);
    expect(
      sourceDiagnosticMessage({ code: "source_no_extractable_text" }),
    ).toMatch(/no readable text/i);
    expect(sourceDiagnosticMessage({ code: "source_too_large" })).toMatch(
      /maximum supported size/i,
    );
    expect(
      sourceDiagnosticMessage({ code: "source_prepare_dispatch_failed" }),
    ).toMatch(/Reading couldn't start/i);
    expect(sourceDiagnosticMessage({ code: "source_read_timed_out" })).toMatch(
      /took too long/i,
    );
    expect(sourceDiagnosticMessage({ code: "source_text_unstorable" })).toMatch(
      /couldn't be saved/i,
    );
    expect(sourceDiagnosticMessage({ code: "unknown_code" })).not.toBe(
      "Review the file and prepare it again.",
    );
  });

  it("classifies blocking non-repairable diagnostics as failed even when draft_digest is present", () => {
    const parserFailureWithDraft = {
      state: "needs_repair",
      draft_digest: "sha256:abc",
      preview: {
        diagnostics: [
          {
            code: "source_no_extractable_text",
            severity: "blocking",
            span: { source_id: "src_1" },
            message: "This PDF has no extractable text.",
          },
        ],
      },
    };
    expect(
      isFailureDiagnostic(parserFailureWithDraft.preview.diagnostics[0]),
    ).toBe(true);
    expect(sourcesFailed(parserFailureWithDraft)).toBe(true);
    expect(canRetrySources(parserFailureWithDraft)).toBe(true);

    const privacyRepair = {
      state: "needs_repair",
      draft_digest: "sha256:abc",
      preview: {
        diagnostics: [
          {
            code: "source_privacy_unresolved",
            severity: "blocking",
            span: { source_id: "src_1" },
          },
        ],
      },
    };
    expect(sourcesFailed(privacyRepair)).toBe(false);
    expect(canRetrySources(privacyRepair)).toBe(false);
  });

  it("matches a failed document row by expected source_id even when preview.sources omits it", () => {
    const docId = "11111111-2222-3333-4444-555555555555";
    const rows = sourceRows(
      [
        {
          key: `document:${docId}`,
          kind: "document",
          name: "scanned-policy.pdf",
          purpose: "policy",
        },
      ],
      {
        state: "needs_repair",
        draft_digest: "sha256:def",
        preview: {
          sources: [],
          diagnostics: [
            {
              code: "source_no_extractable_text",
              severity: "blocking",
              span: { source_id: `src_${docId.replaceAll("-", "")}` },
              message: "Scanned PDF has no readable text.",
            },
          ],
        },
      },
    );
    expect(rows[0]).toMatchObject({
      status: "failed",
      purpose: "policy",
      failureReason: "Scanned PDF has no readable text.",
    });
  });
});

describe("resolveDesignReviewState single source of truth", () => {
  const baseReview = {
    status: REVIEW_STATUS.AWAITING,
    tables: [],
    tools: [],
    rules: [{ id: "r1", text: "Greet the caller." }],
    use_cases: [{ id: "u1", text: "Check an order." }],
  };
  const policySources = {
    reviewId: "rev-1",
    items: [
      {
        key: "document:11111111-2222-3333-4444-555555555555",
        kind: "document",
        name: "policy.pdf",
        purpose: "policy",
      },
    ],
  };
  const readyAcceptable = {
    state: "ready",
    ready: true,
    policyRuleCount: 2,
    body: { review_id: "rev-1" },
  };
  const readySourceReview = {
    state: "ready",
    draft_digest: "sha256:ok",
    preview: {
      sources: [
        {
          pin: { source_id: "src_1", role: "policy" },
          filename: "policy.pdf",
          statements: [
            { statement_id: "s1", text: "Rule one", page: 1 },
            { statement_id: "s2", text: "Rule two", page: 1 },
          ],
        },
      ],
      proposals: {
        policy_rules: [
          {
            rule_id: "pr1",
            statement_id: "s1",
            status: "supported",
            title: "Rule one",
          },
          {
            rule_id: "pr2",
            statement_id: "s2",
            status: "supported",
            title: "Rule two",
          },
        ],
      },
      diagnostics: [],
    },
  };

  it("shows Reading sources (never Awaiting approval) and matching chat while policy sources are reading", () => {
    const state = resolveDesignReviewState({
      review: baseReview,
      sources: policySources,
      sourceReview: { state: "reading", preview: {} },
    });
    expect(state.canApprove).toBe(false);
    expect(state.approveDisabled).toBe(true);
    expect(state.headerStatus).toBe(ENV_STATUS.READING_SOURCES);
    expect(state.chatBlockedMessage).not.toBe(REVIEW_COPY.chatBlocked);
    expect(state.chatBlockedMessage).toMatch(/Reading your sources/i);
    expect(state.sourceSummary).toEqual({
      state: "reading",
      hasPolicy: true,
      policyRules: 0,
    });
    expect(
      REVIEW_COPY.summary({
        tables: 0,
        tools: 0,
        rules: 14,
        useCases: 8,
        sourceSummary: state.sourceSummary,
      }),
    ).toBe(
      "14 rules from the agent (policy rules pending) · 8 use cases. Reading sources. Nothing is built until you approve.",
    );
  });

  it("shows Source failed (never Awaiting approval) when a source fails to read", () => {
    const state = resolveDesignReviewState({
      review: baseReview,
      sources: policySources,
      sourceReview: {
        state: "needs_repair",
        draft_digest: "sha256:d",
        preview: {
          diagnostics: [
            {
              code: "source_parse_failed",
              severity: "blocking",
              span: {},
              message: "This PDF could not be parsed.",
            },
          ],
        },
      },
    });
    expect(state.canApprove).toBe(false);
    expect(state.approveDisabled).toBe(true);
    expect(state.headerStatus).toBe(ENV_STATUS.SOURCE_FAILED);
    expect(state.chatBlockedMessage).not.toBe(REVIEW_COPY.chatBlocked);
    expect(state.chatBlockedMessage).toMatch(/Try again or remove it/i);
    expect(
      REVIEW_COPY.summary({
        tables: 0,
        tools: 0,
        rules: 14,
        useCases: 8,
        sourceSummary: state.sourceSummary,
      }),
    ).toMatch(/policy rules not included/i);
  });

  it("flips to Awaiting approval and includes policy rules only when Approve is enabled", () => {
    const state = resolveDesignReviewState({
      review: baseReview,
      sources: policySources,
      sourceReview: readySourceReview,
      acceptable: readyAcceptable,
    });
    expect(state.canApprove).toBe(true);
    expect(state.approveDisabled).toBe(false);
    expect(state.headerStatus).toBe(ENV_STATUS.AWAITING_APPROVAL);
    expect(state.chatBlockedMessage).toBe(REVIEW_COPY.chatBlocked);
    expect(
      REVIEW_COPY.summary({
        tables: 0,
        tools: 0,
        rules: 14,
        useCases: 8,
        sourceSummary: state.sourceSummary,
      }),
    ).toBe(
      "14 agent rules · 2 policy rules · 8 use cases. Nothing is built until you approve.",
    );
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: {
          state: "reading",
          preview: {
            sources: [{ pin: { source_id: "src_d1", role: "policy" } }],
          },
        },
      }),
    ).toMatchObject({
      canApprove: false,
      approveDisabled: true,
      sourcesBlock: "applyingSources",
      headerStatus: ENV_STATUS.APPLYING_SOURCES,
      chatBlockedMessage: REVIEW_COPY.chatByState.applyingSources,
      runBlockedReason: REVIEW_COPY.runBlockedByState.applyingSources,
      approveTip: REVIEW_COPY.approveBlocked.applyingSources,
    });

    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: {
          state: "needs_repair",
          preview: {
            sources: [{ pin: { source_id: "src_d1", role: "policy" } }],
            diagnostics: [
              {
                code: "source_privacy_unresolved",
                severity: "blocking",
                span: { source_id: "src_d1" },
              },
            ],
          },
        },
        applyingSources: true,
      }),
    ).toMatchObject({
      canApprove: false,
      approveDisabled: true,
      sourcesBlock: "applyingSources",
      headerStatus: ENV_STATUS.APPLYING_SOURCES,
    });

    expect(
      REVIEW_COPY.summary({
        tables: 0,
        tools: 0,
        rules: 14,
        useCases: 8,
        sourceSummary: { state: "applying", hasPolicy: true, policyRules: 0 },
      }),
    ).toBe(
      "14 rules from the agent (updating policy rules) · 8 use cases. Applying source changes. Nothing is built until you approve.",
    );
  });

  it("never reports Awaiting approval while applying changes or reading sources", () => {
    const state = resolveDesignReviewState({
      reviewLoading: true,
      sources: policySources,
      jobStage: "applying_sources",
      jobSourceReview: { state: "reading", applying: true },
    });
    expect(state.headerStatus).toBe(ENV_STATUS.APPLYING_SOURCES);
    expect(state.approveDisabled).toBe(true);
  });

  it.each([
    ["loading", { reviewLoading: true }],
    ["load error", { reviewError: true }],
    ["parked", { review: baseReview, parked: true }],
    ["agent changed", { review: { ...baseReview, agent_changed: true } }],
    ["empty world", { review: { ...baseReview, rules: [], use_cases: [] } }],
    ["editing a rule", { review: baseReview, editingOpen: true }],
    [
      "source choices incomplete",
      {
        review: baseReview,
        sources: policySources,
        sourceReview: readySourceReview,
        acceptable: { state: "ready", ready: false, body: null },
      },
    ],
    [
      "adding sources",
      {
        review: baseReview,
        sources: policySources,
        sourceReview: { state: "accepting", preview: {} },
      },
    ],
    [
      "unknown non-open review status",
      {
        review: { ...baseReview, status: "superseded" },
      },
    ],
  ])(
    "never reports Awaiting approval when %s disables Approve",
    (_label, input) => {
      const state = resolveDesignReviewState(input);
      expect(state.approveDisabled).toBe(true);
      expect(state.headerStatus).not.toBe(ENV_STATUS.AWAITING_APPROVAL);
      expect(
        withReviewHeaderStatus({ id: "e1", awaitingApproval: true }, state)
          .awaitingApproval,
      ).toBe(false);
    },
  );

  it("maps an unknown non-open review status to Needs changes / Not ready", () => {
    const state = resolveDesignReviewState({
      review: { ...baseReview, status: "superseded" },
    });
    expect(state.headerStatus).toBe(ENV_STATUS.NEEDS_CHANGES);
    expect(state.headerLabel).toBe("Not ready");
    expect(state.chatBlockedMessage).toBe(REVIEW_COPY.chatByState.unavailable);
  });

  it("handles audit #56 edge cases: cold-load, remount loading, retry/remove busy, cancelled/expired, priority, unavailable summary, and canRetrySources", () => {
    // P0-4: fresh retry_sources (no draft_digest / no preview sources) is NOT applying even if jobStage is stale.
    expect(
      isApplyingSourceReview(
        { state: "reading", draft_digest: null, preview: { sources: [] } },
        { jobStage: "applying_sources", jobSourceReview: { applying: true } },
      ),
    ).toBe(false);
    expect(
      isApplyingSourceReview(
        { state: "reading", draft_digest: "sha256:prev", preview: {} },
        {},
      ),
    ).toBe(true);

    // P0-5: cold-load uses jobStage/jobSourceReview instead of flashing readingSources; remount ready with acceptable=null holds loadingSources.
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: null,
        jobStage: "source_read_failed",
        jobSourceReview: { state: "needs_repair", failed: true },
      }),
    ).toMatchObject({
      sourcesBlock: "sourceFailed",
      headerStatus: ENV_STATUS.SOURCE_FAILED,
    });
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: readySourceReview,
        acceptable: null,
      }),
    ).toMatchObject({
      sourcesBlock: "loadingSources",
      headerStatus: ENV_STATUS.READING,
      headerLabel: "Loading sources",
      approveDisabled: true,
    });

    // P1-7: mutating (remove/retry in flight) disables Approve; cancelled/expired never map to sourceChoices.
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: readySourceReview,
        acceptable: readyAcceptable,
        mutatingSources: true,
      }),
    ).toMatchObject({
      approveDisabled: true,
      sourcesBlock: "readingSources",
      headerStatus: ENV_STATUS.READING_SOURCES,
    });
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: { state: "cancelled", preview: {} },
      }),
    ).toMatchObject({
      sourcesBlock: "sourceCancelled",
      headerStatus: ENV_STATUS.CANCELLED,
      headerLabel: "Cancelled",
    });
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: { state: "expired", preview: {} },
      }),
    ).toMatchObject({
      sourcesBlock: "sourceExpired",
      headerStatus: ENV_STATUS.EXPIRED,
    });

    // P2-10: unavailable summary copy matches Retry under Sources.
    expect(
      REVIEW_COPY.summary({
        tables: 0,
        tools: 0,
        rules: 2,
        useCases: 1,
        sourceSummary: {
          state: "unavailable",
          hasPolicy: false,
          policyRules: 0,
        },
      }),
    ).toContain("The sources couldn't be loaded. Retry under Sources.");

    // P2-11: approveTip prioritizes sourcesBlock over editingOpen, matching header/chat.
    expect(
      resolveDesignReviewState({
        review: baseReview,
        sources: policySources,
        sourceReview: {
          state: "needs_repair",
          preview: {
            diagnostics: [
              { code: "source_parse_failed", severity: "blocking", span: {} },
            ],
          },
        },
        editingOpen: true,
      }),
    ).toMatchObject({
      headerStatus: ENV_STATUS.SOURCE_FAILED,
      approveTip: REVIEW_COPY.approveBlocked.sourceFailed,
    });

    // P2-13: canRetrySources is false on repairable-only source_schema_ambiguous even without draft_digest.
    expect(
      canRetrySources({
        state: "needs_repair",
        draft_digest: null,
        preview: {
          diagnostics: [
            { code: "source_schema_ambiguous", severity: "blocking", span: {} },
          ],
        },
      }),
    ).toBe(false);
  });

  it("maps sourceRows accurately for needs_review, batch abort not_read, cancelled, and expired", () => {
    const d1 = "11111111-2222-3333-4444-555555555555";
    const d2 = "99999999-2222-3333-4444-555555555555";
    const twoItems = [
      {
        key: `document:${d1}`,
        kind: "document",
        name: "a.pdf",
        purpose: "policy",
      },
      {
        key: `document:${d2}`,
        kind: "document",
        name: "b.pdf",
        purpose: "reference",
      },
    ];
    const repairRows = sourceRows([twoItems[0]], {
      state: "needs_repair",
      draft_digest: "sha256:x",
      preview: {
        sources: [
          {
            pin: { source_id: `src_${d1.replaceAll("-", "")}`, role: "policy" },
            origin: { document_id: d1 },
          },
        ],
        diagnostics: [
          {
            code: "source_privacy_unresolved",
            severity: "blocking",
            span: { source_id: `src_${d1.replaceAll("-", "")}` },
          },
        ],
      },
    });
    expect(repairRows[0].status).toBe("needs_review");

    const abortRows = sourceRows(twoItems, {
      state: "needs_repair",
      draft_digest: null,
      preview: {
        sources: [],
        diagnostics: [
          {
            code: "source_parse_failed",
            severity: "blocking",
            span: { source_id: `src_${d1.replaceAll("-", "")}` },
          },
        ],
      },
    });
    expect(abortRows.map((row) => row.status)).toEqual(["failed", "not_read"]);

    expect(
      sourceRows([twoItems[0]], { state: "cancelled", preview: {} })[0].status,
    ).toBe("cancelled");
    expect(
      sourceRows([twoItems[0]], { state: "expired", preview: {} })[0].status,
    ).toBe("expired");
  });
});

describe("resolveSourceReviewState for standalone source reviews", () => {
  it("reports Reading sources, Source failed, Needs review, and Awaiting approval from one state", () => {
    expect(
      resolveSourceReviewState({
        sourceReview: { state: "reading" },
        jobStage: "reading_sources",
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.READING_SOURCES,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: {
          state: "reading",
          preview: { sources: [{ pin: { source_id: "src_1" } }] },
        },
        jobStage: "applying_sources",
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.APPLYING_SOURCES,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: { state: "needs_repair" },
        panelState: {
          reviewId: "rev-1",
          state: "needs_repair",
          canAccept: false,
          accepting: false,
          applying: true,
          pending: true,
          stale: false,
        },
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.APPLYING_SOURCES,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: {
          state: "needs_repair",
          draft_digest: "sha256:x",
          preview: {
            diagnostics: [
              { code: "source_too_large", severity: "blocking", span: {} },
            ],
          },
        },
        jobStage: "source_read_failed",
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.SOURCE_FAILED,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: {
          state: "ready",
          draft_digest: "sha256:x",
          scope: { schema_digest: "sha256:s" },
        },
        panelState: {
          reviewId: "rev-1",
          state: "ready",
          canAccept: false,
          accepting: false,
          pending: false,
          stale: false,
        },
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_REVIEW,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: {
          state: "ready",
          draft_digest: "sha256:x",
          scope: { schema_digest: "sha256:s" },
        },
        panelState: {
          reviewId: "rev-1",
          state: "ready",
          canAccept: true,
          accepting: false,
          pending: false,
          stale: false,
        },
      }),
    ).toMatchObject({
      canApprove: true,
      headerStatus: ENV_STATUS.AWAITING_APPROVAL,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: { state: "accepted" },
        jobStage: "source_review_dispatch_pending",
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.BUILDING,
    });

    expect(
      resolveSourceReviewState({
        sourceReview: null,
        jobSourceReview: { state: "ready" },
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.READING,
      headerLabel: "Loading sources",
    });

    expect(
      resolveSourceReviewState({ sourceReview: { state: "expired" } }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.EXPIRED,
    });
    expect(
      resolveSourceReviewState({ sourceReview: { state: "cancelled" } }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.CANCELLED,
      headerLabel: "Cancelled",
    });
    expect(
      resolveSourceReviewState({
        sourceReview: { state: "ready" },
        panelState: {
          reviewId: "rev-1",
          state: "ready",
          canAccept: true,
          cancelling: true,
          pending: true,
        },
      }),
    ).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.CANCELLING,
    });
  });

  it("reports a failed source-review fetch as Couldn't load sources (never Source failed) and preserves cached review on refetch error", () => {
    const designUnavailable = resolveDesignReviewState({
      review: {
        status: REVIEW_STATUS.AWAITING,
        rules: [{ id: "r1", text: "Rule" }],
        use_cases: [{ id: "u1", text: "Use case" }],
        tables: [],
        tools: [],
      },
      sources: { reviewId: "rev-1", items: [{ key: "document:d1", name: "a.pdf" }] },
      sourceReview: null,
      sourceLoadFailed: true,
    });
    expect(designUnavailable).toMatchObject({
      sourcesBlock: "sourcesUnavailable",
      headerStatus: ENV_STATUS.NEEDS_CHANGES,
      headerLabel: "Couldn't load sources",
      headerTooltip: REVIEW_COPY.approveBlocked.sourcesUnavailable,
      chatBlockedMessage: REVIEW_COPY.chatByState.sourcesUnavailable,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourcesUnavailable,
    });
    expect(designUnavailable.chatBlockedMessage).not.toMatch(/couldn't be read/i);

    const standaloneUnavailable = resolveSourceReviewState({
      sourceReview: null,
      sourceLoadFailed: true,
    });
    expect(standaloneUnavailable).toMatchObject({
      canApprove: false,
      headerStatus: ENV_STATUS.NEEDS_CHANGES,
      headerLabel: "Couldn't load sources",
      headerTooltip: REVIEW_COPY.approveBlocked.sourcesUnavailable,
      chatEmptyMessage: REVIEW_COPY.sourceReviewChat.unavailable.empty,
      chatFrozenReason: REVIEW_COPY.sourceReviewChat.unavailable.frozen,
      runBlockedReason: REVIEW_COPY.runBlockedByState.sourcesUnavailable,
    });
    expect(standaloneUnavailable.chatEmptyMessage).not.toMatch(
      /couldn't be read/i,
    );

    // Failed background refetch while cached sourceReview exists must not clobber valid ready state.
    const cachedReady = resolveSourceReviewState({
      sourceReview: {
        state: "ready",
        draft_digest: "sha256:x",
        scope: { schema_digest: "sha256:s" },
      },
      sourceLoadFailed: true,
      panelState: {
        reviewId: "rev-1",
        state: "ready",
        canAccept: true,
        accepting: false,
        pending: false,
        stale: false,
      },
    });
    expect(cachedReady).toMatchObject({
      canApprove: true,
      headerStatus: ENV_STATUS.AWAITING_APPROVAL,
    });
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
    "source_processor_failed",
    "source_processor_empty_response",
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
