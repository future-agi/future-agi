import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SourceReviewPanel from "../SourceReviewPanel";
import { sourceReviewKey } from "src/api/simulate-environments/sourceImports";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: api }));

const path = "/simulate/api/harness-source-reviews/review-1/";
const preview = {
  draft_digest: "sha256:before",
  sources: [
    {
      pin: { source_id: "orders", role: "seed_records" },
      filename: "orders.csv",
      fields: [{ source_field: "order_id" }],
      row_count: 1,
    },
  ],
};
const repair = {
  id: "review-1",
  scope: { kind: "design", id: "job-1", schema_digest: "sha256:schema" },
  state: "needs_repair",
  revision: 2,
  draft_digest: preview.draft_digest,
  preview,
};
const privateText = {
  ...repair,
  preview: {
    ...preview,
    sources: [
      {
        pin: { source_id: "private", role: "reference" },
        filename: "Requests.txt",
      },
    ],
    diagnostics: [
      {
        code: "source_privacy_unresolved",
        severity: "blocking",
        span: { source_id: "private", page: 3 },
      },
    ],
  },
};
const policyId = "src_3bdd:page:1:statement";
const orderRule = "Responses must include “order number”";
const refundRule = "Responses must include “Refund ID”";
const policyPreview = {
  ...preview,
  sources: [
    {
      pin: { source_id: "src_3bdd", role: "policy" },
      filename: "refund-rules.pdf",
      statements: [
        'The response must contain "order number".',
        "Refunds are paid back within 5 business days.",
        'Always include "Refund ID" in every reply.',
      ].map((text, i) => ({
        page: 1,
        text,
        statement_id: `${policyId}:${[2, 4, 5][i]}`,
        text_truncated: false,
      })),
    },
  ],
  proposals: {
    policy_rules: [
      [2, "supported", orderRule],
      [4, "unsupported"],
      [5, "supported", refundRule],
    ].map(([n, status, title]) => ({
      rule_id: `${policyId}:${n}:rule`,
      statement_id: `${policyId}:${n}`,
      status,
      ...(title && { title }),
    })),
  },
};
let serverReview;

afterEach(() => vi.useRealTimers());

beforeEach(() => {
  window.sessionStorage.clear();
  serverReview = repair;
  api.get.mockReset().mockImplementation(async () => ({ data: serverReview }));
  api.post.mockReset();
});

function mount(onAccepted, cachedReview, compact = false, personalMode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (cachedReview)
    client.setQueryData(sourceReviewKey("review-1"), cachedReview);
  return render(
    <QueryClientProvider client={client}>
      <SourceReviewPanel
        reviewId="review-1"
        ownerId="job-1"
        canEdit
        compact={compact}
        defaultPersonalDataMode={personalMode}
        acceptLabel="Approve sources and start build"
        onAccepted={onAccepted}
      />
    </QueryClientProvider>,
  );
}

describe("Prebuild source review", () => {
  it("reauthorizes the server preview before displaying cached source details", async () => {
    api.get.mockRejectedValueOnce(new Error("This review is not available."));
    mount(undefined, repair);
    expect(screen.queryByText("orders.csv")).toBeNull();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This review is not available.",
    );
    expect(screen.queryByText("orders.csv")).toBeNull();
  });

  it("offers Retry when the review can't be loaded, and shows it once Retry loads it", async () => {
    api.get.mockRejectedValueOnce(new Error("The review could not load."));
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The review could not load.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("orders.csv")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("keeps inferred-schema edits out of a review pinned to a template table", async () => {
    serverReview = {
      ...repair,
      scope: { ...repair.scope, target_table: "orders" },
    };
    mount();
    expect(await screen.findByText("orders.csv")).toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Identify records by" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Prepare again|Apply/ }),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel review" })).toBeEnabled();
  });

  it("repairs inferred fields and launches only after approving the new revision", async () => {
    const onAccepted = vi.fn();
    api.post
      .mockImplementationOnce(async () => {
        serverReview = {
          ...repair,
          scope: { ...repair.scope, schema_digest: "sha256:new-schema" },
          state: "ready",
          revision: 3,
          draft_digest: "sha256:repaired",
          preview: {
            ...preview,
            draft_digest: "sha256:repaired",
            proposals: {
              field_mappings: [
                {
                  source_id: "orders",
                  mapping: {
                    source_field: "order_id",
                    target_field: "order_id",
                    is_stable_id: true,
                  },
                },
              ],
            },
          },
        };
        return { data: serverReview };
      })
      .mockImplementationOnce(async () => {
        serverReview = { ...serverReview, state: "accepted", revision: 4 };
        return { data: serverReview };
      });
    mount(onAccepted);
    expect(await screen.findByText("orders.csv")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Approve sources and start build" }),
    ).toBeNull();
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Identify records by" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "order_id" }));
    fireEvent.keyDown(screen.getByRole("option", { name: "order_id" }), {
      key: "Escape",
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    const approve = await screen.findByRole("button", {
      name: "Approve sources and start build",
    });
    expect(onAccepted).not.toHaveBeenCalled();
    expect(api.post).toHaveBeenNthCalledWith(1, `${path}reprepare/`, {
      expected_revision: 2,
      idempotency_key: expect.any(String),
      schema_repairs: [{ source_id: "orders", identity_fields: ["order_id"] }],
    });

    fireEvent.click(approve);
    expect(
      await screen.findByText("Source review accepted."),
    ).toBeInTheDocument();
    expect(api.post).toHaveBeenNthCalledWith(
      2,
      `${path}accept/`,
      expect.objectContaining({
        decisions: expect.objectContaining({
          record_reviews: [
            expect.objectContaining({
              audience: { tested_agent: true, participant_ids: [] },
            }),
          ],
        }),
        expected_revision: 3,
        expected_schema_digest: "sha256:new-schema",
        expected_draft_digest: "sha256:repaired",
      }),
    );
    expect(onAccepted).toHaveBeenCalledExactlyOnceWith(serverReview, {
      reviewId: serverReview.id,
      ...api.post.mock.calls[1][1],
    });
  });
  it("keeps a four-page source collapsed until the reviewer asks to see the text", async () => {
    // An accepted review can't be edited, but its text can still be read.
    serverReview = {
      ...repair,
      state: "accepted",
      preview: {
        ...preview,
        sources: [
          {
            pin: { source_id: "doc", role: "reference" },
            filename: "Refund policy.pdf",
            statements: [
              "Refund policy",
              "First business rule.",
              "Second business rule.",
              "Third business rule.",
            ].map((text, i) => ({
              text,
              page: i + 1,
              statement_id: String(i),
            })),
          },
        ],
      },
    };
    mount(null, null, true);
    expect(await screen.findByText("Refund policy.pdf")).toBeVisible();
    expect(screen.queryByText("First business rule.")).toBeNull();
    const show = screen.getByRole("button", { name: "Show text" });
    expect(show).toBeEnabled();
    fireEvent.click(show);
    expect(await screen.findByText("First business rule.")).toBeVisible();
    expect(screen.getByText("4 pages · 11 words")).toBeVisible();
    expect(screen.queryByText("Refund policy")).toBeNull();
  });
  it("shows safe row and column counts before a preselected destination", async () => {
    serverReview = {
      ...repair,
      scope: { ...repair.scope, kind: "environment" },
      preview: {
        ...preview,
        sources: [
          {
            pin: { source_id: "orders", role: "seed_records" },
            filename: "orders.csv",
            row_count: 13,
            field_count: 4,
          },
        ],
        destination_tables: ["customers", "orders"],
        suggested_target_table: "orders",
      },
    };
    mount();
    const counts = await screen.findByText(
      "Structured scenario data · 13 rows · 4 columns",
    );
    const table = screen.getByRole("combobox", { name: "Scenario data table" });
    expect(
      counts.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(table).toHaveTextContent("orders");
    expect(
      screen.getByRole("button", { name: "Prepare for this table" }),
    ).toBeEnabled();
  });
  it("checkable rules show under Rules, ticked by default, and an unticked one is sent as reference_only", async () => {
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    api.post.mockResolvedValue({
      data: { ...serverReview, state: "accepted", revision: 3 },
    });
    mount(null, null, true);
    const keep = await screen.findByRole("checkbox", { name: orderRule });
    const drop = screen.getByRole("checkbox", { name: refundRule });
    expect(keep).toBeChecked();
    expect(drop).toBeChecked();
    expect(screen.getAllByText("From refund-rules.pdf, page 1")).toHaveLength(
      2,
    );
    expect(
      screen.getByText("2 of 2 checkable rules graded, listed under Rules"),
    ).toBeInTheDocument();
    fireEvent.click(drop);
    expect(
      await screen.findByText("Not graded. Kept as reference."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("1 of 2 checkable rules graded, listed under Rules"),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Approve sources and start build" }),
    );
    await screen.findByText("Source review accepted.");
    expect(
      api.post.mock.calls[0][1].decisions.policy_reviews[0].rules.map(
        ({ proposal, decision }) => [proposal.rule_id, decision],
      ),
    ).toEqual([
      [`${policyId}:2:rule`, "accepted"],
      [`${policyId}:4:rule`, "reference_only"],
      [`${policyId}:5:rule`, "reference_only"],
    ]);
  });

  it("hands its accept to another page's button when asked, without its own Cancel or Approve", async () => {
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    const onAcceptable = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve and build"
          onAcceptable={onAcceptable}
        />
      </QueryClientProvider>,
    );
    const drop = await screen.findByRole("checkbox", { name: refundRule });
    expect(
      screen.queryByRole("button", { name: "Approve and build" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel review" })).toBeNull();
    const ready = onAcceptable.mock.calls.at(-1)[0];
    expect(ready).toMatchObject({
      state: "ready",
      ready: true,
      body: {
        review_id: "review-1",
        expected_revision: 2,
        expected_draft_digest: preview.draft_digest,
        expected_schema_digest: "sha256:schema",
      },
    });
    fireEvent.click(drop);
    const changed = onAcceptable.mock.calls.at(-1)[0];
    expect(changed.body.idempotency_key).not.toBe(ready.body.idempotency_key);
    expect(changed.body.decisions.policy_reviews[0].rules.at(-1).decision).toBe(
      "reference_only",
    );
    expect(api.post).not.toHaveBeenCalled();
  });

  it("takes back its ready report when it goes away, so a removed source can't enable Approve", async () => {
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    const onAcceptable = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve and build"
          onAcceptable={onAcceptable}
        />
      </QueryClientProvider>,
    );
    await screen.findByRole("checkbox", { name: refundRule });
    expect(onAcceptable.mock.calls.at(-1)[0]).toMatchObject({ ready: true });
    unmount();
    expect(onAcceptable).toHaveBeenLastCalledWith(null);
  });

  it("waits on an accept the server finishes in the background, then reports it once", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const onAccepted = vi.fn();
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    api.post.mockImplementation(async () => {
      serverReview = { ...serverReview, state: "accepting" };
      return { data: serverReview };
    });
    mount(onAccepted);
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Approve sources and start build",
      }),
    );
    expect(
      await screen.findByRole("button", { name: "Approving…" }),
    ).toBeDisabled();
    expect(onAccepted).not.toHaveBeenCalled();
    // The next poll finds the background apply done.
    serverReview = { ...serverReview, state: "accepted", revision: 3 };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(
      await screen.findByText("Source review accepted.", {}, { timeout: 3000 }),
    ).toBeInTheDocument();
    expect(onAccepted).toHaveBeenCalledExactlyOnceWith(serverReview, {
      reviewId: serverReview.id,
      ...api.post.mock.calls[0][1],
    });
  });

  it("lets the reviewer cancel while the server is still accepting", async () => {
    serverReview = { ...repair, state: "accepting", preview: policyPreview };
    api.post.mockImplementation(async () => {
      serverReview = { ...serverReview, state: "cancelled" };
      return { data: serverReview };
    });
    mount();
    expect(
      await screen.findByRole("button", { name: "Approving…" }),
    ).toBeDisabled();
    const cancel = screen.getByRole("button", { name: "Cancel review" });
    expect(cancel).toBeEnabled();
    fireEvent.click(cancel);
    await vi.waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][0]).toMatch(/cancel/);
  });

  it("shows why a background accept failed and lets the reviewer retry", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      preview: policyPreview,
      acceptance_error: "source_processor_unavailable",
    };
    mount();
    expect(
      await screen.findByText(
        "The document reader is unavailable right now. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve sources and start build" }),
    ).toBeEnabled();
  });

  it("shows specific copy for source_processor_unavailable instead of the generic fallback", async () => {
    serverReview = {
      ...repair,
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
    mount();
    expect(
      await screen.findByText(
        "The document reader is unavailable right now. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Review the file and prepare it again."),
    ).toBeNull();
  });

  it("an accepted review ticks only accepted_rule_ids", async () => {
    serverReview = {
      ...repair,
      state: "accepted",
      preview: {
        ...policyPreview,
        sources: [
          {
            ...policyPreview.sources[0],
            accepted_rule_ids: [`${policyId}:5:rule`],
          },
        ],
      },
    };
    mount();
    expect(
      await screen.findByRole("checkbox", { name: refundRule }),
    ).toBeChecked();
    expect(screen.getByRole("checkbox", { name: orderRule })).not.toBeChecked();
  });

  it("a withheld file says how many pages it has, not that it has no text", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      preview: {
        ...preview,
        sources: [
          {
            pin: { source_id: "kb", role: "reference" },
            filename: "Returns handbook",
            origin: { kind: "knowledge_base", kb_id: "kb-1" },
            statements: [1, 2, 2].map((page, i) => ({
              page,
              statement_id: `kb:${i}`,
            })),
          },
        ],
      },
    };
    mount();
    expect(
      await screen.findByText("2 pages · text not shown in this review"),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Returns handbook" }),
    ).toHaveAttribute("href", expect.stringContaining("kb-1"));
  });

  it.each([
    ["Keep", "keep_text_sources"],
    ["Replace (suggested)", "synthetic_text_sources"],
    ["Remove personal details", "redact_text_sources"],
  ])("repairs a flagged text source with %s", async (label, field) => {
    serverReview = privateText;
    api.post.mockResolvedValue({
      data: { ...serverReview, state: "ready", revision: 3 },
    });
    mount();
    expect(await screen.findByText("Personal data, your choice")).toBeVisible();
    fireEvent.click(screen.getByRole("radio", { name: label }));
    expect(api.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    await screen.findByRole("button", {
      name: "Approve sources and start build",
    });
    expect(api.post).toHaveBeenCalledWith(`${path}reprepare/`, {
      expected_revision: 2,
      idempotency_key: expect.any(String),
      [field]: ["private"],
    });
  });

  it("picks the suggested choice for every flagged file and applies them all with one button", async () => {
    serverReview = {
      ...privateText,
      preview: {
        ...privateText.preview,
        sources: [
          ...privateText.preview.sources,
          {
            pin: { source_id: "faq", role: "reference" },
            filename: "FAQ.txt",
          },
        ],
        diagnostics: [
          ...privateText.preview.diagnostics,
          {
            code: "source_privacy_unresolved",
            severity: "blocking",
            span: { source_id: "faq", page: 1 },
          },
        ],
      },
    };
    api.post.mockResolvedValue({
      data: { ...serverReview, state: "ready", revision: 3 },
    });
    mount();
    const replaced = await screen.findAllByRole("radio", {
      name: "Replace (suggested)",
    });
    expect(replaced).toHaveLength(2);
    replaced.forEach((radio) => expect(radio).toBeChecked());
    expect(
      screen.queryByRole("button", { name: /Apply personal data choice/ }),
    ).toBeNull();
    fireEvent.click(screen.getAllByRole("radio", { name: "Keep" })[1]);
    const apply = screen.getByRole("button", { name: "Apply 2 fixes" });
    expect(screen.getByText(/can't be changed in this review/)).toBeVisible();
    fireEvent.click(apply);
    await vi.waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${path}reprepare/`, {
        expected_revision: 2,
        idempotency_key: expect.any(String),
        synthetic_text_sources: ["private"],
        keep_text_sources: ["faq"],
      }),
    );
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it("keeps what was detected and what each choice does folded away until asked", async () => {
    serverReview = privateText;
    mount();
    const about = await screen.findByRole("button", {
      name: "About these choices",
    });
    expect(screen.queryByText(/detected on page 3/)).toBeNull();
    fireEvent.click(about);
    expect(await screen.findByText(/detected on page 3/)).toBeVisible();
    expect(
      screen.getByText(
        "Emails and phone numbers are swapped for made-up ones.",
      ),
    ).toBeVisible();
  });

  it("brings back a changed choice after a reload", async () => {
    serverReview = privateText;
    const first = mount();
    fireEvent.click(await screen.findByRole("radio", { name: "Keep" }));
    first.unmount();
    mount();
    expect(await screen.findByRole("radio", { name: "Keep" })).toBeChecked();
    expect(
      screen.getByRole("radio", { name: "Replace (suggested)" }),
    ).not.toBeChecked();
  });

  it("keeps Apply busy and the old preview on screen while the sources are read again", async () => {
    let answer;
    api.post.mockImplementationOnce(
      () => new Promise((resolve) => (answer = resolve)),
    );
    mount();
    fireEvent.mouseDown(
      await screen.findByRole("combobox", { name: "Identify records by" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "order_id" }));
    fireEvent.keyDown(screen.getByRole("option", { name: "order_id" }), {
      key: "Escape",
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    const busy = () => {
      expect(
        screen.getByRole("button", { name: /Applying fixes/ }),
      ).toBeDisabled();
      expect(screen.getByText("orders.csv")).toBeInTheDocument();
      expect(
        screen.getByText("Reading the sources again with your changes…"),
      ).toBeInTheDocument();
      expect(screen.queryByText("Reading sources…")).toBeNull();
    };
    busy();
    // The answer remounts the review; its "reading" state keeps the button busy.
    await vi.waitFor(() => expect(answer).toBeTypeOf("function"));
    serverReview = { ...repair, state: "reading", revision: 3 };
    answer({ data: serverReview });
    // The reading review hides the column controls once it has remounted.
    await vi.waitFor(() =>
      expect(
        screen.queryByRole("combobox", { name: "Identify records by" }),
      ).toBeNull(),
    );
    busy();
  });

  it("forgets Apply once its answer skips reading, so a later read isn't the button's", async () => {
    api.post.mockImplementationOnce(async () => {
      serverReview = { ...repair, revision: 3 };
      return { data: serverReview };
    });
    mount();
    fireEvent.mouseDown(
      await screen.findByRole("combobox", { name: "Identify records by" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "order_id" }));
    fireEvent.keyDown(screen.getByRole("option", { name: "order_id" }), {
      key: "Escape",
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    await vi.waitFor(() => expect(api.post).toHaveBeenCalled());
    const visibility = vi.spyOn(document, "visibilityState", "get");
    try {
      visibility.mockReturnValue("hidden");
      fireEvent(document, new Event("visibilitychange"));
      serverReview = {
        ...repair,
        state: "reading",
        revision: 4,
        draft_digest: null,
        preview: {},
      };
      // Coming back to the tab refetches; the review is now being read for another reason.
      visibility.mockReturnValue("visible");
      fireEvent(document, new Event("visibilitychange"));
      expect(await screen.findByText("Reading sources…")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Apply/ })).toBeNull();
    } finally {
      visibility.mockRestore();
    }
  });

  it("a personal data Apply keeps its button busy while the files are read again", async () => {
    serverReview = privateText;
    api.post.mockImplementationOnce(async () => {
      serverReview = { ...privateText, state: "reading", revision: 3 };
      return { data: serverReview };
    });
    mount();
    fireEvent.click(await screen.findByRole("radio", { name: "Keep" }));
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    await vi.waitFor(() => {
      expect(
        screen.getByText("Reading the sources again with your changes…"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: /Applying fixes/ }),
      ).toBeDisabled();
      expect(screen.queryByText("Reading sources…")).toBeNull();
    });
  });

  it("groups empty columns and shows the identity suggestion next to its repair", async () => {
    const dates = ["2026-07-14", "2026-07-15", "2026-07-16"];
    serverReview = {
      ...repair,
      preview: {
        ...preview,
        sources: [
          {
            ...preview.sources[0],
            fields: [
              {
                source_field: "order_id",
                inferred_type: "string",
                null_count: 0,
                unique_count: 1,
              },
              ...dates.map((source_field) => ({
                source_field,
                inferred_type: "string",
                null_count: 1,
                unique_count: 0,
              })),
            ],
          },
        ],
        destination_schema: {
          repair_choices: [
            ...dates.map((name) => ({
              source_id: "orders",
              decision: "keep_text",
              fields: [name],
            })),
            {
              source_id: "orders",
              decision: "choose_identity",
              fields: ["order_id", ...dates],
            },
          ],
        },
        diagnostics: dates.map(() => ({
          code: "source_schema_needs_repair",
          severity: "blocking",
          span: { source_id: "orders" },
        })),
      },
    };
    mount();
    expect(await screen.findByText(/3 empty columns/)).toBeVisible();
    expect(screen.getByText(/Suggested: order_id/)).toBeVisible();
    expect(screen.queryByText("source schema needs repair")).toBeNull();
    expect(screen.getByRole("button", { name: "Apply 1 fix" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    await vi.waitFor(() =>
      expect(api.post).toHaveBeenCalledWith(`${path}reprepare/`, {
        expected_revision: 2,
        idempotency_key: expect.any(String),
        schema_repairs: [
          {
            source_id: "orders",
            text_fields: dates,
            identity_fields: ["order_id"],
          },
        ],
      }),
    );
  });
  it("changes the destination of the same ready review without allowing acceptance of old mappings", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      scope: {
        ...repair.scope,
        kind: "environment",
        target_table: "customers",
      },
      preview: {
        ...preview,
        destination_tables: ["customers", "orders"],
        suggested_target_table: "orders",
      },
    };
    api.post.mockResolvedValue({
      data: {
        ...serverReview,
        revision: 3,
        scope: { ...serverReview.scope, target_table: "orders" },
      },
    });
    mount();
    fireEvent.mouseDown(
      await screen.findByRole("combobox", { name: "Scenario data table" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "orders" }));
    expect(
      screen.getByRole("button", { name: /Add \d+ changes?/ }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Prepare for this table" }),
    );
    await screen.findByText(/Table: orders/);
    expect(api.post).toHaveBeenCalledWith(`${path}reprepare/`, {
      expected_revision: 2,
      idempotency_key: expect.any(String),
      target_table: "orders",
    });
  });
  it("shows safe reasons beside rejected row numbers", async () => {
    serverReview = {
      ...repair,
      preview: {
        ...preview,
        sources: [
          {
            ...preview.sources[0],
            rejected_rows: [3],
            rejected_count: 1,
            rejected_row_details: [
              { row: 3, reasons: ["Found 3 cells, expected 2."] },
            ],
          },
        ],
      },
    };
    mount();
    expect(
      await screen.findByText(/Row 3: Found 3 cells, expected 2/),
    ).toBeVisible();
  });
  it("blocks a review without a stable ID until the reviewer picks a unique mapped column", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      preview: {
        ...preview,
        sources: [
          {
            ...preview.sources[0],
            row_count: 2,
            fields: [
              {
                source_field: "item",
                inferred_type: "string",
                null_count: 0,
                unique_count: 2,
              },
              {
                source_field: "status",
                inferred_type: "string",
                null_count: 0,
                unique_count: 1,
              },
            ],
          },
        ],
        proposals: {
          field_mappings: ["item", "status"].map((name) => ({
            source_id: "orders",
            mapping: {
              source_field: name,
              target_field: name,
              data_type: "string",
              is_stable_id: false,
            },
          })),
        },
      },
    };
    api.post.mockResolvedValue({
      data: { ...serverReview, state: "accepted", revision: 3 },
    });
    mount();
    const approve = await screen.findByRole("button", {
      name: "Approve sources and start build",
    });
    expect(approve).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "status is a stable ID" }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "item is a stable ID" }),
    );
    expect(approve).toBeEnabled();
    fireEvent.click(approve);
    await screen.findByText("Source review accepted.");
    expect(
      api.post.mock.calls[0][1].decisions.record_reviews[0].fields[0],
    ).toMatchObject({ source_field: "item", is_stable_id: true });
  });
  it("records: choosing Keep sends personal_data_mode keep and allows accept", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      preview: {
        ...preview,
        proposals: {
          field_mappings: [
            {
              source_id: "orders",
              mapping: {
                source_field: "order_id",
                target_field: "order_id",
                is_stable_id: true,
                personal_data: true,
              },
            },
          ],
        },
      },
    };
    api.post.mockResolvedValue({
      data: { ...serverReview, state: "accepted", revision: 3 },
    });
    mount(undefined, undefined, false, "none");
    const approve = await screen.findByRole("button", {
      name: "Approve sources and start build",
    });
    expect(approve).toBeDisabled();
    fireEvent.click(screen.getByRole("radio", { name: "Keep" }));
    expect(approve).toBeEnabled();
    fireEvent.click(approve);
    await screen.findByText("Source review accepted.");
    expect(
      api.post.mock.calls[0][1].decisions.record_reviews[0].personal_data_mode,
    ).toBe("keep");
  });
  it("recomputes personal data modes after reprepare and blocks accept until every flagged file has Keep or Replace", async () => {
    const onAcceptable = vi.fn();
    serverReview = repair;
    api.post.mockImplementationOnce(async () => {
      serverReview = {
        ...repair,
        state: "ready",
        revision: 2,
        draft_digest: "sha256:after-repair",
        preview: {
          ...preview,
          draft_digest: "sha256:after-repair",
          sources: [
            {
              ...preview.sources[0],
              fields: [
                { source_field: "order_id" },
                { source_field: "email", personal_data_suspected: true },
              ],
            },
          ],
          proposals: {
            field_mappings: [
              {
                source_id: "orders",
                mapping: {
                  source_field: "order_id",
                  target_field: "order_id",
                  is_stable_id: true,
                },
              },
              {
                source_id: "orders",
                mapping: {
                  source_field: "email",
                  target_field: "email",
                },
              },
            ],
          },
        },
      };
      return { data: serverReview };
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          defaultPersonalDataMode="none"
          acceptLabel="Approve and build"
          onAcceptable={onAcceptable}
        />
      </QueryClientProvider>,
    );
    fireEvent.mouseDown(
      await screen.findByRole("combobox", { name: "Identify records by" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "order_id" }));
    fireEvent.keyDown(screen.getByRole("option", { name: "order_id" }), {
      key: "Escape",
    });
    fireEvent.click(screen.getByRole("button", { name: "Apply 1 fix" }));
    expect(
      await screen.findByRole("radio", { name: "Keep" }),
    ).toBeInTheDocument();
    expect(onAcceptable.mock.calls.at(-1)[0]).toMatchObject({
      state: "ready",
      ready: false,
      body: null,
    });
    fireEvent.click(screen.getByRole("radio", { name: "Keep" }));
    expect(onAcceptable.mock.calls.at(-1)[0]).toMatchObject({
      state: "ready",
      ready: true,
      body: {
        decisions: {
          record_reviews: [
            expect.objectContaining({
              source_id: "orders",
              personal_data_mode: "keep",
            }),
          ],
        },
      },
    });
  });

  it("keeps clipped policy wording as a reference passage without a tick", async () => {
    const text = "The response must contain " + "X".repeat(1974);
    serverReview = {
      ...repair,
      state: "ready",
      preview: {
        ...preview,
        sources: [
          {
            pin: { source_id: "p", role: "policy" },
            filename: "Policy.pdf",
            statements: [
              { statement_id: "s", page: 1, text, text_truncated: true },
            ],
          },
        ],
        proposals: {
          policy_rules: [
            {
              rule_id: "r",
              statement_id: "s",
              status: "supported",
              title: "Responses must include “X”",
            },
          ],
        },
      },
    };
    mount();
    expect(await screen.findByText(`${text}…`)).toBeVisible();
    expect(
      screen.queryByRole("checkbox", { name: "Responses must include “X”" }),
    ).toBeNull();
  });

  it("keeps a personal data Keep choice across remounts in sessionStorage", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      preview: {
        ...preview,
        sources: [
          {
            ...preview.sources[0],
            fields: [
              { source_field: "order_id" },
              { source_field: "email", personal_data_suspected: true },
            ],
          },
        ],
        proposals: {
          field_mappings: [
            {
              source_id: "orders",
              mapping: {
                source_field: "order_id",
                target_field: "order_id",
                is_stable_id: true,
              },
            },
            {
              source_id: "orders",
              mapping: {
                source_field: "email",
                target_field: "email",
              },
            },
          ],
        },
      },
    };
    const first = mount(undefined, undefined, false, "none");
    fireEvent.click(await screen.findByRole("radio", { name: "Keep" }));
    expect(screen.getByRole("radio", { name: "Keep" })).toBeChecked();

    first.unmount();
    mount(undefined, undefined, false, "none");

    expect(await screen.findByRole("radio", { name: "Keep" })).toBeChecked();
  });

  it("hides the repair button when no fixes are chosen and uses an outlined approve button while changing tables", async () => {
    serverReview = {
      ...repair,
      state: "ready",
      scope: {
        ...repair.scope,
        kind: "environment",
        target_table: "customers",
      },
      preview: {
        ...preview,
        destination_tables: ["customers", "orders"],
        suggested_target_table: "orders",
      },
    };
    mount();
    const approve = await screen.findByRole("button", {
      name: /Add \d+ changes?/,
    });
    expect(approve).toHaveClass("MuiButton-contained");
    expect(
      screen.queryByRole("button", { name: /Prepare again|Apply/ }),
    ).toBeNull();

    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Scenario data table" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "orders" }));

    expect(
      screen.getByRole("button", { name: "Prepare for this table" }),
    ).toHaveClass("MuiButton-contained");
    expect(approve).toHaveClass("MuiButton-outlined");
  });

  it("prefers the server diagnostic reason and never falls back to only 'Review the file and prepare it again.'", async () => {
    serverReview = {
      ...repair,
      state: "needs_repair",
      draft_digest: null,
      preview: {
        sources: [],
        diagnostics: [
          {
            code: "source_parse_failed",
            severity: "blocking",
            span: {},
            message: "Password-protected PDFs can't be read.",
          },
          {
            code: "source_processor_unavailable",
            severity: "blocking",
            span: {},
          },
        ],
      },
    };
    mount();
    expect(
      await screen.findByText("Password-protected PDFs can't be read."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/The document reader is unavailable right now/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Review the file and prepare it again."),
    ).toBeNull();
  });

  it("reports standalone approve readiness via onApprovalStateChange without hiding its own buttons", async () => {
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    const onApprovalStateChange = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve sources and start build"
          onApprovalStateChange={onApprovalStateChange}
        />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole("button", {
        name: "Approve sources and start build",
      }),
    ).toBeEnabled();
    expect(onApprovalStateChange.mock.calls.at(-1)[0]).toMatchObject({
      reviewId: "review-1",
      state: "ready",
      canAccept: true,
    });
  });

  it("suppresses only failure diagnostics already shown on rows and keeps unmatched batch, extra, and KB failures visible", async () => {
    const shownDiag = {
      code: "source_parse_failed",
      severity: "blocking",
      span: { source_id: "src_doc1" },
      message: "Password-protected PDFs can't be read.",
    };
    const secondSameSourceDiag = {
      code: "source_size_exceeded",
      severity: "blocking",
      span: { source_id: "src_doc1" },
      message: "This file exceeds the 25 MB upload limit.",
    };
    const batchDiag = {
      code: "source_limit_exceeded",
      severity: "blocking",
      span: {},
      message: "Too many sources were attached to this build.",
    };
    const unmatchedKbDiag = {
      code: "source_no_extractable_text",
      severity: "blocking",
      span: { source_id: "src_kb_1" },
      message: "Knowledge base document has no readable text.",
    };
    serverReview = {
      ...repair,
      state: "needs_repair",
      draft_digest: null,
      preview: {
        sources: [],
        diagnostics: [
          shownDiag,
          secondSameSourceDiag,
          batchDiag,
          unmatchedKbDiag,
        ],
      },
    };
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          inlineActions
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve and build"
          suppressedFailureDiagnostics={[shownDiag]}
        />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByText("Too many sources were attached to this build."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("This file exceeds the 25 MB upload limit."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Knowledge base document has no readable text."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Password-protected PDFs can't be read."),
    ).toBeNull();
  });

  it("shows Applying changes… instead of Reading sources… on reload when serverApplying or prior preview/digest is present", async () => {
    serverReview = { ...repair, state: "reading", revision: 3 };
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve sources and start build"
        />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Applying changes…")).toBeInTheDocument();
    expect(screen.queryByText("Reading sources…")).toBeNull();
  });

  it("reports applying: false when state is ready even if serverApplying is still stale true", async () => {
    serverReview = { ...repair, state: "ready", preview: policyPreview };
    const onApprovalStateChange = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <SourceReviewPanel
          compact
          serverApplying
          reviewId="review-1"
          ownerId="job-1"
          canEdit
          acceptLabel="Approve sources and start build"
          onApprovalStateChange={onApprovalStateChange}
        />
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole("button", {
        name: "Approve sources and start build",
      }),
    ).toBeEnabled();
    expect(onApprovalStateChange.mock.calls.at(-1)[0]).toMatchObject({
      reviewId: "review-1",
      state: "ready",
      canAccept: true,
      applying: false,
    });
  });
});
