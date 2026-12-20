import { useEffect } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DesignReviewStage from "../DesignReviewStage";
import { REVIEW_COPY, REVIEW_STATUS } from "../designReview.constants";
import { approveBlockedBy, sourceRows } from "../designReview.utils";

const review = {
  status: REVIEW_STATUS.AWAITING,
  created_at: new Date().toISOString(),
  tables: [],
  tools: [],
  rules: [{ id: "r1", text: "Greet the caller." }],
  use_cases: [{ id: "u1", text: "Check an order.", planned_scenarios: 2 }],
  actors: [],
  unsupported: [],
  brief: {},
  revision: "a".repeat(64),
};

const DOC = "11111111-2222-3333-4444-555555555555";
const items = [
  { key: `document:${DOC}`, kind: "document", name: "guest-policy.pdf" },
];
const sources = { reviewId: "review-1", items };
const readPolicy = {
  pin: { source_id: `src_${DOC.replaceAll("-", "")}`, role: "policy" },
  origin: { document_id: DOC },
  filename: "document.txt",
};
const acceptBody = {
  review_id: "review-1",
  expected_revision: 3,
  expected_draft_digest: `sha256:${"b".repeat(64)}`,
  expected_schema_digest: `sha256:${"c".repeat(64)}`,
  decisions: {},
  idempotency_key: "k1",
};

const approve = { mutate: vi.fn(), isPending: false };
const mutation = { mutate: vi.fn(), isPending: false };
const retry = { mutate: vi.fn(), isPending: false };
const remove = { mutate: vi.fn(), isPending: false };
let sourceReview;
let sourceLoadFailed;
let acceptable;
let designLoading;

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock(
  "src/api/simulate-environments/designReview",
  async (importOriginal) => ({
    isDesignClosed: (await importOriginal()).isDesignClosed,
    getDesignImpact: vi.fn(),
    useDesignReview: () => ({
      data: designLoading ? undefined : review,
      isLoading: designLoading,
      isError: false,
      refetch: vi.fn(),
    }),
    useAddDesignEdit: () => mutation,
    useUndoDesignEdit: () => mutation,
    useApproveDesign: () => approve,
    useDiscardDesign: () => mutation,
    useRetryDesignSources: () => retry,
    useRemoveDesignSource: () => remove,
  }),
);
vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: () => ({
    data: sourceReview,
    isError: sourceLoadFailed,
  }),
}));
vi.mock("../../sources/SourceReviewPanel", () => ({
  default: function Panel({ onAcceptable, onApplying }) {
    useEffect(() => {
      onAcceptable(acceptable);
    }, [onAcceptable]);
    return (
      <div>
        Source details
        <button type="button" onClick={() => onApplying(true, 3)}>
          Apply fixes in the panel
        </button>
      </div>
    );
  },
}));
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

const expectNoStrip = () => {
  expect(screen.queryByTestId("build-strip")).toBeNull();
  expect(screen.queryByText(/Building environment/)).toBeNull();
};

const approveButton = () =>
  screen.getByRole("button", { name: REVIEW_COPY.approve });

beforeEach(() => {
  window.sessionStorage.clear();
  approve.mutate.mockClear();
  retry.mutate.mockClear();
  remove.mutate.mockClear();
  sourceReview = {
    state: "ready",
    draft_digest: acceptBody.expected_draft_digest,
    preview: { sources: [readPolicy], diagnostics: [] },
  };
  acceptable = { state: "ready", ready: true, body: acceptBody };
  sourceLoadFailed = false;
  designLoading = false;
});

describe("DesignReviewStage with sources", () => {
  it("lists the files under Sources, below the Brief, and keeps them listed beside the source details", () => {
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(
      screen.getByText(REVIEW_COPY.sourcesWithFiles(items.length)),
    ).toBeInTheDocument();
    expect(screen.getAllByText(REVIEW_COPY.sources.label)).toHaveLength(2);
    expect(screen.getByText("guest-policy.pdf")).toBeInTheDocument();
    expect(screen.getByText(REVIEW_COPY.sources.read)).toBeInTheDocument();
    expect(screen.getByText("Source details")).toBeInTheDocument();
  });

  it("says Applying, not Reading, while an Apply reads the files again, and drops it once they are read", () => {
    sourceReview = { ...sourceReview, revision: 3 };
    const { rerender } = render(
      <DesignReviewStage envId="e1" sources={sources} />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Apply fixes in the panel" }),
    );
    sourceReview = { state: "reading", revision: 3, preview: {} };
    rerender(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.sources.applying)).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.sources.reading)).toBeNull();
    expect(screen.getByText(/Applying source changes/i)).toBeInTheDocument();
    expect(approveButton()).toBeDisabled();
    expect(approveButton().parentElement).toHaveAttribute(
      "aria-label",
      REVIEW_COPY.approveBlocked.applyingSources,
    );

    sourceReview = {
      state: "ready",
      revision: 4,
      draft_digest: acceptBody.expected_draft_digest,
      preview: { sources: [readPolicy], diagnostics: [] },
    };
    rerender(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.queryByText(REVIEW_COPY.sources.applying)).toBeNull();
    expect(screen.getByText(REVIEW_COPY.sources.read)).toBeInTheDocument();
    expect(approveButton()).toBeEnabled();
  });

  it("approves the design and the sources with one button", () => {
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(approveButton()).toBeEnabled();
    fireEvent.click(approveButton());
    expect(approve.mutate).toHaveBeenCalledWith(
      { revision: review.revision, sources: acceptBody },
      expect.any(Object),
    );
  });

  it("shows the plain review and the file still read, with Approve disabled", () => {
    sourceReview = { state: "reading", preview: {} };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(
      screen.getByText(/Nothing is built until you approve/),
    ).toBeInTheDocument();
    expectNoStrip();
    expect(screen.getByText("Greet the caller.")).toBeInTheDocument();
    expect(screen.getByText(REVIEW_COPY.sources.reading)).toBeInTheDocument();
    expect(approveButton()).toBeDisabled();
    expect(approveButton().parentElement).toHaveAttribute(
      "aria-label",
      REVIEW_COPY.approveBlocked.readingSources,
    );
  });

  it("shows the summary once the file is read", () => {
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expectNoStrip();
    expect(screen.queryByText(/^Reading /)).toBeNull();
    expect(
      screen.getByText(/Nothing is built until you approve/),
    ).toBeInTheDocument();
  });

  it("waits while the sources are read", () => {
    sourceReview = { state: "reading", preview: {} };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.sources.reading)).toBeInTheDocument();
    expect(screen.queryByText("Source details")).toBeNull();
    expect(approveButton()).toBeDisabled();
  });

  it("shows a failed read once, in the source details, never a spinner, and offers try again and remove", () => {
    sourceReview = {
      state: "needs_repair",
      draft_digest: null,
      preview: {
        diagnostics: [
          {
            code: "source_processor_unavailable",
            severity: "blocking",
            span: {},
          },
        ],
      },
    };
    acceptable = { state: "needs_repair", ready: false, body: null };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.sources.failed)).toBeInTheDocument();
    expect(screen.getByText("Source details")).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.sources.reading)).toBeNull();
    expect(approveButton()).toBeDisabled();

    fireEvent.click(
      screen.getByRole("button", { name: REVIEW_COPY.sources.tryAgain }),
    );
    expect(retry.mutate).toHaveBeenCalledTimes(1);

    fireEvent.click(
      screen.getByRole("button", {
        name: REVIEW_COPY.sources.removeNamed("guest-policy.pdf"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: REVIEW_COPY.sources.removeConfirm }),
    );
    expect(remove.mutate).toHaveBeenCalledWith(
      `document:${DOC}`,
      expect.any(Object),
    );
  });

  it("shows a specific failure reason on the source row and offers Try again + Remove even when draft_digest is present", () => {
    const policyItems = [
      {
        key: `document:${DOC}`,
        kind: "document",
        name: "guest-policy.pdf",
        purpose: "policy",
      },
    ];
    sourceReview = {
      state: "needs_repair",
      draft_digest: "sha256:partial",
      preview: {
        sources: [readPolicy],
        diagnostics: [
          {
            code: "source_no_extractable_text",
            severity: "blocking",
            span: { source_id: readPolicy.pin.source_id },
            message:
              "This PDF has no extractable text (it may be scanned images).",
          },
        ],
      },
    };
    acceptable = { state: "needs_repair", ready: false, body: null };
    render(
      <DesignReviewStage
        envId="e1"
        sources={{ reviewId: "review-1", items: policyItems }}
      />,
    );
    expect(
      screen.getByText(
        "This PDF has no extractable text (it may be scanned images).",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Review the file and prepare it again."),
    ).toBeNull();
    expect(
      screen.getByText(
        /1 rule from the agent \(policy rules not included\) · 1 use case/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: REVIEW_COPY.sources.tryAgain }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", {
        name: REVIEW_COPY.sources.removeNamed("guest-policy.pdf"),
      }),
    ).toBeEnabled();
    expect(approveButton()).toBeDisabled();
  });

  it("says policy rules are pending while reading and shows policy rule count without reload once read", () => {
    const policyItems = [
      {
        key: `document:${DOC}`,
        kind: "document",
        name: "guest-policy.pdf",
        purpose: "policy",
      },
    ];
    const policySources = { reviewId: "review-1", items: policyItems };
    sourceReview = { state: "reading", preview: {} };
    acceptable = null;
    const { rerender } = render(
      <DesignReviewStage envId="e1" sources={policySources} />,
    );
    expect(
      screen.getByText(/1 rule from the agent \(policy rules pending\)/i),
    ).toBeInTheDocument();
    expect(approveButton()).toBeDisabled();

    sourceReview = {
      state: "ready",
      draft_digest: acceptBody.expected_draft_digest,
      preview: {
        sources: [
          {
            ...readPolicy,
            statements: [
              { statement_id: "s1", text: "Always verify ID.", page: 1 },
              { statement_id: "s2", text: "Never refund cash.", page: 1 },
            ],
          },
        ],
        proposals: {
          policy_rules: [
            {
              rule_id: "pr1",
              statement_id: "s1",
              status: "supported",
              title: "Always verify ID.",
            },
            {
              rule_id: "pr2",
              statement_id: "s2",
              status: "supported",
              title: "Never refund cash.",
            },
          ],
        },
        diagnostics: [],
      },
    };
    acceptable = {
      state: "ready",
      ready: true,
      policyRuleCount: 2,
      body: acceptBody,
    };
    rerender(<DesignReviewStage envId="e1" sources={policySources} />);
    expect(
      screen.getByText(/1 agent rule · 2 policy rules · 1 use case/i),
    ).toBeInTheDocument();
    expect(approveButton()).toBeEnabled();
  });

  it("opens the source details with Retry when the source review can't be loaded, never Reading", () => {
    sourceReview = undefined;
    sourceLoadFailed = true;
    acceptable = null;
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText("Source details")).toBeInTheDocument();
    expect(screen.getByText("guest-policy.pdf")).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.sources.reading)).toBeNull();
    expect(approveButton()).toBeDisabled();
    expect(approveButton().parentElement).toHaveAttribute(
      "aria-label",
      REVIEW_COPY.approveBlocked.sourcesUnavailable,
    );
  });

  it("waits for the person's choices on the sources", () => {
    acceptable = { state: "ready", ready: false, body: null };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(approveButton()).toBeDisabled();
  });

  it("never approves with the choices made on a review a remove replaced", () => {
    const { rerender } = render(
      <DesignReviewStage envId="e1" sources={sources} />,
    );
    expect(approveButton()).toBeEnabled();

    rerender(
      <DesignReviewStage
        envId="e1"
        sources={{ reviewId: "review-2", items }}
      />,
    );

    expect(approveButton()).toBeDisabled();
    expect(approveButton().parentElement).toHaveAttribute(
      "aria-label",
      REVIEW_COPY.approveBlocked.loadingSources,
    );
  });

  it("shows the source acceptance refusal at the top when the design reopens", () => {
    sourceReview = {
      ...sourceReview,
      acceptance_error: "source_privacy_unresolved",
    };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Personal data needs review before this file can be used.",
    );
  });

  it("shows the same loading as a build without files while the design loads", () => {
    designLoading = true;
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.queryByText(REVIEW_COPY.title)).toBeNull();
    expect(
      screen.queryByRole("button", { name: REVIEW_COPY.approve }),
    ).toBeNull();
  });
});

describe("DesignReviewStage never renders a blank review", () => {
  const failedRead = {
    state: "needs_repair",
    draft_digest: null,
    preview: {
      diagnostics: [
        {
          code: "source_processor_unavailable",
          severity: "blocking",
          span: {},
        },
      ],
    },
  };
  const cases = ["reading", "read", "failed"];
  const badge = {
    reading: REVIEW_COPY.sources.reading,
    read: null,
    failed: REVIEW_COPY.sources.failed,
  };
  const block = {
    reading: "readingSources",
    read: null,
    failed: "sourceFailed",
  };

  it.each(cases)("sources %s", (sourceState) => {
    sourceReview = {
      reading: { state: "reading", preview: {} },
      read: sourceReview,
      failed: failedRead,
    }[sourceState];
    if (sourceState === "failed")
      acceptable = { state: "needs_repair", ready: false, body: null };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.title)).toBeInTheDocument();
    expect(screen.getAllByText(REVIEW_COPY.sources.label)).toHaveLength(2);
    if (badge[sourceState])
      expect(screen.getAllByText(badge[sourceState]).length).toBeGreaterThan(0);
    else expect(screen.getByText("Source details")).toBeInTheDocument();
    expect(screen.getByText("Greet the caller.")).toBeInTheDocument();
    expectNoStrip();
    const expected = block[sourceState];
    if (expected) {
      expect(approveButton()).toBeDisabled();
      expect(approveButton().parentElement).toHaveAttribute(
        "aria-label",
        REVIEW_COPY.approveBlocked[expected],
      );
    } else {
      expect(approveButton()).toBeEnabled();
    }
  });
});

describe("approveBlockedBy", () => {
  const ready = { state: "ready", preview: { diagnostics: [] } };
  it.each([
    [{ sourceReview: undefined }, "readingSources"],
    [{ sourceReview: undefined, loadFailed: true }, "sourcesUnavailable"],
    [{ sourceReview: { state: "reading" } }, "readingSources"],
    [{ sourceReview: { state: "accepting" } }, "addingSources"],
    [
      {
        sourceReview: {
          state: "needs_repair",
          preview: {
            diagnostics: [
              { code: "source_too_large", severity: "blocking", span: {} },
            ],
          },
        },
      },
      "sourceFailed",
    ],
    [{ sourceReview: ready, acceptable: { ready: false } }, "sourceChoices"],
    [
      { sourceReview: ready, acceptable: { ready: true, body: acceptBody } },
      null,
    ],
  ])("%o blocks with %s", (input, expected) => {
    expect(approveBlockedBy(input)).toBe(expected);
  });
});

describe("sourceRows", () => {
  it("never shows Reading for a review that failed to load", () => {
    expect(sourceRows(items, undefined).map((row) => row.status)).toEqual([
      "reading",
    ]);
    expect(sourceRows(items, undefined, true).map((row) => row.status)).toEqual(
      ["unavailable"],
    );
  });

  it("marks only the file a diagnostic names as failed", () => {
    const other = "99999999-2222-3333-4444-555555555555";
    const rows = sourceRows(
      [...items, { key: `document:${other}`, kind: "document", name: "b" }],
      {
        state: "needs_repair",
        preview: {
          sources: [
            readPolicy,
            {
              pin: { source_id: `src_${other.replaceAll("-", "")}` },
              origin: { document_id: other },
            },
          ],
          diagnostics: [
            {
              code: "source_no_extractable_text",
              severity: "blocking",
              span: { source_id: `src_${other.replaceAll("-", "")}` },
            },
          ],
        },
      },
    );
    expect(rows.map((row) => row.status)).toEqual(["read", "failed"]);
  });
});
