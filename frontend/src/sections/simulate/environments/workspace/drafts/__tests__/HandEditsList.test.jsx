import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { render, screen, within } from "src/utils/test-utils";
import { draftsKey } from "src/api/simulate-environments/versions";
import HandEditsList from "../HandEditsList";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const FIRST = "0123456789abcdef0123456789abcdef";
const SECOND = "fedcba9876543210fedcba9876543210";
const draft = {
  id: "d1",
  revision: 4,
  handEdits: [
    {
      id: FIRST,
      kind: "rule",
      op: "edit",
      summary: "Reworded rule R2",
      at: "2026-12-22T09:00:00Z",
      by: "Asha",
    },
    {
      id: SECOND,
      kind: "tool",
      op: "remove",
      summary: "Removed tool issue_refund",
      at: "2026-12-22T09:05:00Z",
      by: "Ravi",
    },
  ],
};

let queryClient;
const renderList = (props = {}) =>
  render(<HandEditsList envId="env-1" draft={draft} {...props} />, {
    queryClient,
  });

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockResolvedValue({
    data: { environment: null, suite: null },
  });
});

describe("HandEditsList", () => {
  it("lists each hand edit's summary and who made it, oldest first", () => {
    renderList();
    const list = screen.getByRole("region", { name: "Edits by hand" });
    const text = list.textContent;
    expect(text.indexOf("Reworded rule R2")).toBeLessThan(
      text.indexOf("Removed tool issue_refund"),
    );
    expect(within(list).getByText(/^Asha · /)).toBeInTheDocument();
    expect(within(list).getByText(/^Ravi · /)).toBeInTheDocument();
  });

  it("renders nothing when the draft has no hand edits", () => {
    const { container } = renderList({ draft: { ...draft, handEdits: [] } });
    expect(container).toBeEmptyDOMElement();
  });

  it("undoes one edit by its id with the draft's revision", async () => {
    const user = userEvent.setup();
    renderList();
    await user.click(
      screen.getByRole("button", { name: "Undo Removed tool issue_refund" }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/env-1/drafts/hand-edits/${SECOND}/undo/`,
      { expected_revision: 4 },
    );
  });

  it("says why an undo was refused in the list's alert line and reads the drafts again", async () => {
    queryClient.setQueryData(draftsKey("env-1"), { environment: null });
    vi.mocked(axios.post).mockRejectedValueOnce({
      error: "hand_edit_superseded",
      statusCode: 409,
      message: "A later edit changed this rule. Undo that one first.",
    });
    const user = userEvent.setup();
    renderList();
    await user.click(
      screen.getByRole("button", { name: "Undo Reworded rule R2" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "A later edit changed this rule. Undo that one first.",
    );
    expect(queryClient.getQueryState(draftsKey("env-1")).isInvalidated).toBe(
      true,
    );
  });

  it("offers a viewer no Undo", () => {
    renderList({ canEdit: false });
    expect(screen.getByText("Reworded rule R2")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Undo/ })).toBeNull();
  });

  it("holds Undo while the builder is busy", () => {
    renderList({ reason: "The builder is working." });
    expect(
      screen.getByRole("button", { name: "Undo Reworded rule R2" }),
    ).toBeDisabled();
  });
});
