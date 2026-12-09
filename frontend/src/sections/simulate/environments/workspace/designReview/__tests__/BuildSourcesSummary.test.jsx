import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ReviewSources from "../ReviewSources";
import { REVIEW_COPY } from "../designReview.constants";

const COPY = REVIEW_COPY.sources;
const mutation = { mutate: vi.fn(), isPending: false };
let sourceReview;

vi.mock("src/api/simulate-environments/designReview", () => ({
  useRetryDesignSources: () => mutation,
  useRemoveDesignSource: () => mutation,
}));
vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: () => ({ data: sourceReview, isError: false }),
}));
vi.mock("../../sources/SourceReviewPanel", () => ({
  default: () => <div>Source details</div>,
}));

const ids = ["a", "b", "c", "d"].map(
  (c) => `${c.repeat(8)}-2222-3333-4444-555555555555`,
);
const items = ids.map((id, i) => ({
  key: `document:${id}`,
  kind: "knowledge_base_file",
  name: `paper-${i + 1}.pdf`,
}));
const read = (id) => ({
  pin: { source_id: `src_${id.replaceAll("-", "")}`, role: "reference" },
  origin: { document_id: id },
  filename: "document.txt",
});

beforeEach(() => {
  sourceReview = {
    // One file couldn't be read, so the review waits on a repair.
    state: "needs_repair",
    draft_digest: "sha256:d",
    preview: {
      sources: ids.map(read),
      diagnostics: [
        {
          code: "source_parse_failed",
          severity: "blocking",
          span: { source_id: `src_${ids[3].replaceAll("-", "")}` },
        },
      ],
    },
  };
});

const mount = () =>
  render(
    <ReviewSources
      envId="e1"
      reviewId="review-1"
      items={items}
      canEdit
      waiting
      listOnly
    />,
  );

describe("Sources on the build screen", () => {
  it("folds to one line that says how many sources there are and how they read", () => {
    mount();
    const toggle = screen.getByRole("button", { name: /Sources/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("4");
    expect(screen.getByText("3 read")).toBeInTheDocument();
    expect(screen.getByText("1 couldn't read")).toBeInTheDocument();
    expect(screen.queryByText("paper-1.pdf")).toBeNull();
    expect(screen.queryByText("Source details")).toBeNull();
  });

  it("opens to the full list, with Remove, and folds again", () => {
    mount();
    const toggle = screen.getByRole("button", { name: /Sources/ });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    items.forEach(({ name }) =>
      expect(screen.getByText(name)).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: COPY.removeNamed("paper-4.pdf") }),
    ).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
  });
});
