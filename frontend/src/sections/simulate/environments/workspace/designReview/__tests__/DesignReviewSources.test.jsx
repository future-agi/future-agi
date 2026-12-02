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
let acceptable;
let designEnabled;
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
    useDesignReview: (_envId, { enabled } = {}) => {
      designEnabled = enabled;
      return {
        data: enabled === false || designLoading ? undefined : review,
        isLoading: enabled !== false && designLoading,
        isError: false,
        refetch: vi.fn(),
      };
    },
    useAddDesignEdit: () => mutation,
    useUndoDesignEdit: () => mutation,
    useApproveDesign: () => approve,
    useDiscardDesign: () => mutation,
    useRetryDesignSources: () => retry,
    useRemoveDesignSource: () => remove,
  }),
);
vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: () => ({ data: sourceReview }),
}));
vi.mock("../../sources/SourceReviewPanel", () => ({
  default: function Panel({ onAcceptable }) {
    useEffect(() => {
      onAcceptable(acceptable);
    }, [onAcceptable]);
    return <div>Source details</div>;
  },
}));
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

const approveButton = () =>
  screen.getByRole("button", { name: REVIEW_COPY.approve });

beforeEach(() => {
  approve.mutate.mockClear();
  retry.mutate.mockClear();
  remove.mutate.mockClear();
  sourceReview = {
    state: "ready",
    draft_digest: acceptBody.expected_draft_digest,
    preview: { sources: [readPolicy], diagnostics: [] },
  };
  acceptable = { state: "ready", ready: true, body: acceptBody };
  designLoading = false;
});

describe("DesignReviewStage with sources", () => {
  it("lists the files in the brief and under Sources", () => {
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getAllByText("guest-policy.pdf")).toHaveLength(2);
    expect(screen.queryByText(REVIEW_COPY.sourcesValue)).toBeNull();
    expect(screen.getByText("Read")).toBeInTheDocument();
    expect(screen.getAllByText("Rules")).toHaveLength(2);
    expect(screen.getByText("Source details")).toBeInTheDocument();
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

  it("waits for the agent while it is read, with the sources already shown", () => {
    render(<DesignReviewStage envId="e1" sources={sources} designReading />);
    expect(designEnabled).toBe(false);
    expect(screen.getByText(REVIEW_COPY.readingAgent)).toBeInTheDocument();
    expect(screen.getAllByText("guest-policy.pdf")).toHaveLength(2);
    expect(screen.getByText(REVIEW_COPY.brief)).toBeInTheDocument();
    expect(screen.getByTestId("design-reading")).toBeInTheDocument();
    expect(approveButton()).toBeDisabled();
  });

  it("shows the brief with what is known and a loading Design section while the agent is read", () => {
    render(
      <DesignReviewStage
        envId="e1"
        sources={sources}
        designReading
        readingBrief={{
          channel: "voice",
          agent: { name: "Concierge", version: "v3" },
        }}
      />,
    );
    expect(screen.getByText("Concierge · v3")).toBeInTheDocument();
    expect(screen.getByText(REVIEW_COPY.channel.voice)).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.briefRows.description)).toBeNull();
    expect(screen.getByText(REVIEW_COPY.design)).toBeInTheDocument();
    expect(
      screen.getByText(REVIEW_COPY.readingDesignFor("0s")),
    ).toBeInTheDocument();
    [
      REVIEW_COPY.recordsAndTools,
      REVIEW_COPY.rules,
      REVIEW_COPY.useCases,
    ].forEach((label) =>
      expect(screen.getByLabelText(`${label} loading`)).toBeInTheDocument(),
    );
  });

  it("shows the same reading state without sources", () => {
    render(<DesignReviewStage envId="e1" designReading />);
    expect(screen.getByText(REVIEW_COPY.brief)).toBeInTheDocument();
    expect(screen.getByText(REVIEW_COPY.sourcesValue)).toBeInTheDocument();
    expect(screen.getByTestId("design-reading")).toBeInTheDocument();
    expect(approveButton()).toBeDisabled();
  });

  it("waits while the sources are read", () => {
    sourceReview = { state: "reading", preview: {} };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.sources.reading)).toBeInTheDocument();
    expect(screen.queryByText("Source details")).toBeNull();
    expect(approveButton()).toBeDisabled();
  });

  it("shows a failed read with its reason, never a spinner, and offers try again and remove", () => {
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
    expect(
      screen.getByText(
        REVIEW_COPY.sources.failure.source_processor_unavailable,
      ),
    ).toBeInTheDocument();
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
      REVIEW_COPY.approveBlocked.sourceChoices,
    );
  });

  it("keeps the page, its sources and the reason while the design loads", () => {
    designLoading = true;
    sourceReview = { state: "reading", preview: {} };
    render(<DesignReviewStage envId="e1" sources={sources} />);
    expect(screen.getByText(REVIEW_COPY.title)).toBeInTheDocument();
    expect(screen.getAllByText("guest-policy.pdf")).toHaveLength(2);
    expect(screen.getByText(REVIEW_COPY.sources.reading)).toBeInTheDocument();
    expect(
      screen.getByLabelText(REVIEW_COPY.loadingDesign),
    ).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.readingAgent)).toBeNull();
    expect(approveButton()).toBeDisabled();
    expect(approveButton().parentElement).toHaveAttribute(
      "aria-label",
      REVIEW_COPY.approveBlocked.readingSources,
    );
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
  const readingBrief = {
    channel: "chat",
    agent: { name: "Concierge", version: "v1" },
  };
  const cases = [];
  [true, false].forEach((agentReading) =>
    ["reading", "read", "failed"].forEach((sourceState) =>
      [true, false].forEach((readingProps) =>
        cases.push([agentReading, sourceState, readingProps]),
      ),
    ),
  );
  const badge = {
    reading: REVIEW_COPY.sources.reading,
    read: REVIEW_COPY.sources.read,
    failed: REVIEW_COPY.sources.failed,
  };
  const block = {
    reading: "readingSources",
    read: null,
    failed: "sourceFailed",
  };

  it.each(cases)(
    "agent reading %s, sources %s, reading props %s",
    (agentReading, sourceState, readingProps) => {
      sourceReview = {
        reading: { state: "reading", preview: {} },
        read: sourceReview,
        failed: failedRead,
      }[sourceState];
      if (sourceState === "failed")
        acceptable = { state: "needs_repair", ready: false, body: null };
      render(
        <DesignReviewStage
          envId="e1"
          sources={sources}
          designReading={agentReading}
          {...(readingProps
            ? { readingBrief, readingSince: new Date().toISOString() }
            : {})}
        />,
      );
      expect(screen.getByText(REVIEW_COPY.title)).toBeInTheDocument();
      expect(
        screen.getByText(
          `${REVIEW_COPY.sources.count(1)} · ${REVIEW_COPY.sources.subtitle}`,
        ),
      ).toBeInTheDocument();
      expect(screen.getAllByText("guest-policy.pdf")).toHaveLength(2);
      expect(screen.getByText(badge[sourceState])).toBeInTheDocument();
      if (agentReading) {
        expect(screen.getByTestId("design-reading")).toBeInTheDocument();
      } else {
        expect(screen.getByText("Greet the caller.")).toBeInTheDocument();
      }
      const expected = agentReading ? "readingAgent" : block[sourceState];
      if (expected) {
        expect(approveButton()).toBeDisabled();
        expect(approveButton().parentElement).toHaveAttribute(
          "aria-label",
          REVIEW_COPY.approveBlocked[expected],
        );
      } else {
        expect(approveButton()).toBeEnabled();
      }
    },
  );
});

describe("approveBlockedBy", () => {
  const ready = { state: "ready", preview: { diagnostics: [] } };
  it.each([
    [{ designReading: true, sourceReview: ready }, "readingAgent"],
    [{ sourceReview: undefined }, "readingSources"],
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
    expect(rows[1].code).toBe("source_no_extractable_text");
  });
});
