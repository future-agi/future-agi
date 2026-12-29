import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SourceReviewPanel from "../SourceReviewPanel";
import { SOURCE_VISIBILITY_COPY as COPY } from "../sources.constants";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: api }));

const readyReview = {
  id: "review-1",
  scope: { kind: "design", id: "job-1", schema_digest: "sha256:schema" },
  state: "ready",
  revision: 2,
  draft_digest: "sha256:before",
  preview: {
    draft_digest: "sha256:before",
    sources: [
      {
        pin: { source_id: "guide", role: "reference" },
        filename: "guide.txt",
      },
    ],
  },
};
let serverReview;

beforeEach(() => {
  serverReview = readyReview;
  api.get.mockReset().mockImplementation(async () => ({ data: serverReview }));
  api.post.mockReset().mockResolvedValue({
    data: { ...readyReview, state: "accepted", revision: 3 },
  });
});

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SourceReviewPanel
        reviewId="review-1"
        ownerId="job-1"
        canEdit
        compact
        acceptLabel="Approve and build"
      />
    </QueryClientProvider>,
  );
}

describe("Source visibility", () => {
  it("shows the switch and its value next to the sources, with nothing to open", async () => {
    mount();
    const toggle = await screen.findByRole("checkbox", { name: COPY.title });
    expect(toggle).toBeChecked();
    expect(screen.getByText(COPY.title)).toBeVisible();
    expect(screen.getByText(COPY.value(true))).toBeVisible();
    expect(screen.queryByText("Source visibility")).toBeNull();
  });

  it("says the new value when switched off, and sends it with the approval", async () => {
    mount();
    fireEvent.click(await screen.findByRole("checkbox", { name: COPY.title }));
    expect(screen.getByText(COPY.value(false))).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));
    await screen.findByText("Source review accepted.");
    expect(JSON.stringify(api.post.mock.calls[0][1])).toContain(
      '"tested_agent":false',
    );
  });

  it("isn't offered once the review is no longer open", async () => {
    serverReview = { ...readyReview, state: "accepted" };
    mount();
    await screen.findByText("Source review accepted.");
    expect(screen.queryByRole("checkbox", { name: COPY.title })).toBeNull();
  });
});
