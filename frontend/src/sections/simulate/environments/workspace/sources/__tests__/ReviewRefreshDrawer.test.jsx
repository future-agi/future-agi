import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ReviewRefreshDrawer from "../ReviewRefreshDrawer";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: api }));
const snackbar = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: snackbar,
}));

const changesPath =
  "/simulate/api/harness-environments/env-1/sources/src-1/changes/";
const reviewPath = "/simulate/api/harness-source-reviews/review-9/";
const basis = {
  expected_environment_version_id: "env-v3",
  upstream_file_id: "file-2",
};
const pdfChanges = {
  changes: [
    {
      id: "chg-added",
      kind: "added",
      location: { page: 1 },
      before: null,
      after: "Damaged items are refunded with a photo.",
      scenarios: [],
    },
    {
      id: "chg-changed",
      kind: "changed",
      location: { page: 2 },
      before: "Refunds within 30 days.",
      after: "Refunds within 21 days.",
      scenarios: [{ scenario_key: "late-refund", name: "Late refund" }],
    },
  ],
  stale: [
    {
      id: "stale-1",
      scenario_key: "gift-card",
      name: "Gift card refund",
      location: { page: 3 },
      before: "Gift cards are refunded as store credit.",
    },
  ],
  partial_allowed: true,
  saves_as_versions: true,
  next_versions: { environment: 4, suite: 7 },
  basis,
};

let changes;
let review;

function mount() {
  const onClose = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ReviewRefreshDrawer
        envId="env-1"
        source={{ source_id: "src-1", filename: "Refund policy.pdf" }}
        onClose={onClose}
      />
    </QueryClientProvider>,
  );
  return onClose;
}

const item = (name) => screen.getByRole("checkbox", { name: `Update ${name}` });
const applyButton = () => screen.getByRole("button", { name: /^Apply/ });

beforeEach(() => {
  changes = pdfChanges;
  review = null;
  snackbar.mockReset();
  api.post.mockReset();
  api.get.mockReset().mockImplementation(async (path) => ({
    data: path === changesPath ? changes : review,
  }));
});
afterEach(() => vi.useRealTimers());

describe("ReviewRefreshDrawer", () => {
  it("starts with every item ticked, toggles an item from its text and a group from its box", async () => {
    mount();
    expect(await screen.findByText("Page 2 · Changed")).toBeInTheDocument();
    expect(item("Page 1 · Added")).toBeChecked();
    expect(item("Page 2 · Changed")).toBeChecked();
    expect(item("Gift card refund")).toBeChecked();
    expect(applyButton()).toHaveTextContent("Apply 3 changes");
    expect(screen.getByText("Also updates Late refund")).toBeInTheDocument();

    // A click on the item's text toggles it.
    fireEvent.click(screen.getByText("Refunds within 21 days."));
    expect(item("Page 2 · Changed")).not.toBeChecked();
    expect(applyButton()).toHaveTextContent("Apply 2 changes");

    const changeGroup = screen.getByRole("checkbox", {
      name: "Update all: 2 changes in the file",
    });
    fireEvent.click(changeGroup);
    expect(item("Page 1 · Added")).toBeChecked();
    expect(item("Page 2 · Changed")).toBeChecked();
    fireEvent.click(changeGroup);
    expect(item("Page 1 · Added")).not.toBeChecked();
    expect(item("Page 2 · Changed")).not.toBeChecked();
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Update all: 1 scenario out of date",
      }),
    );
    expect(applyButton()).toBeDisabled();
    expect(applyButton()).toHaveTextContent("Apply changes");
  });

  it("strikes the old text on a ticked item and keeps the current text on an unticked one", async () => {
    mount();
    const oldText = await screen.findByText("Refunds within 30 days.");
    const newText = screen.getByText("Refunds within 21 days.");
    expect(oldText.tagName).toBe("DEL");
    expect(newText.tagName).toBe("SPAN");
    fireEvent.click(item("Page 2 · Changed"));
    expect(screen.getByText("Refunds within 30 days.").tagName).toBe("SPAN");
    expect(screen.getByText("Refunds within 21 days.").tagName).toBe("DEL");
    expect(
      screen.getByText("Not updated. Keeps your current text."),
    ).toBeInTheDocument();
    fireEvent.click(item("Gift card refund"));
    expect(
      screen.getByText("Not updated. The scenario stays as it is."),
    ).toBeInTheDocument();
  });

  it("names the scenario version only while a stale item is ticked", async () => {
    mount();
    expect(
      await screen.findByText("Saves environment v4 and scenarios v7"),
    ).toBeInTheDocument();
    fireEvent.click(item("Gift card refund"));
    expect(screen.getByText("Saves environment v4")).toBeInTheDocument();
  });

  it("says the changes go to the draft when a Save must be validated first", async () => {
    changes = { ...pdfChanges, saves_as_versions: false };
    mount();
    expect(
      await screen.findByText(/Adds the changes to the draft/),
    ).toBeInTheDocument();
  });

  it("hides the out-of-date group when a text source sends none", async () => {
    changes = {
      ...pdfChanges,
      changes: pdfChanges.changes.map((one) => ({
        ...one,
        location: null,
        scenarios: [],
      })),
      stale: [],
      next_versions: { environment: 4, suite: null },
    };
    mount();
    expect(await screen.findByText("Added")).toBeInTheDocument();
    expect(screen.queryByText(/out of date/)).toBeNull();
    expect(applyButton()).toHaveTextContent("Apply 2 changes");
  });

  it("keeps single changes ticked on a file that updates as a whole", async () => {
    changes = { ...pdfChanges, partial_allowed: false };
    mount();
    expect(await screen.findByText(/updates as a whole/)).toBeInTheDocument();
    expect(item("Page 1 · Added")).toBeDisabled();
    expect(item("Page 2 · Changed")).toBeDisabled();
    // Out-of-date scenarios stay tickable one by one.
    expect(item("Gift card refund")).toBeEnabled();
  });

  it("posts the ticked ids with the basis, polls until the finish step and names the versions", async () => {
    vi.useFakeTimers({
      toFake: ["setInterval", "clearInterval", "setTimeout", "clearTimeout"],
      shouldAdvanceTime: true,
    });
    api.post.mockResolvedValue({
      data: { review_id: "review-9", state: "reading" },
    });
    review = { id: "review-9", state: "reading", refresh: null };
    const onClose = mount();
    fireEvent.click(await screen.findByText("Refunds within 21 days."));
    fireEvent.click(applyButton());
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledExactlyOnceWith(
        `${changesPath}accept/`,
        {
          accepted: ["chg-added", "stale-1"],
          ...basis,
        },
      ),
    );
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(reviewPath, expect.anything()),
    );
    expect(applyButton()).toHaveTextContent("Applying…");

    // Accepted, but the finish step has not run: keep polling, no message.
    review = { id: "review-9", state: "accepted", refresh: null };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    await waitFor(() =>
      expect(
        api.get.mock.calls.filter(([path]) => path === reviewPath).length,
      ).toBeGreaterThan(1),
    );
    expect(snackbar).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    review = {
      id: "review-9",
      state: "accepted",
      refresh: {
        saved: true,
        error: null,
        environment_version: { id: "ev-4", version_number: 4 },
        suite_version: { id: "sv-7", version_number: 7 },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    await waitFor(() =>
      expect(snackbar).toHaveBeenCalledWith(
        "Saved as environment v4 and scenarios v7.",
        { variant: "success" },
      ),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("says to save from the Save bar when the drafts were left open", async () => {
    api.post.mockResolvedValue({
      data: { review_id: "review-9", state: "reading" },
    });
    review = {
      id: "review-9",
      state: "accepted",
      refresh: {
        saved: false,
        error: "validation_required",
        environment_version: null,
        suite_version: null,
      },
    };
    const onClose = mount();
    fireEvent.click(await screen.findByRole("button", { name: /^Apply/ }));
    await waitFor(() =>
      expect(snackbar).toHaveBeenCalledWith(
        expect.stringMatching(/Save it from the Save bar/),
        { variant: "info" },
      ),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("shows the reason when the review is cancelled and lets the person close", async () => {
    api.post.mockResolvedValue({
      data: { review_id: "review-9", state: "reading" },
    });
    review = {
      id: "review-9",
      state: "cancelled",
      refresh: null,
      acceptance_error: "scenario_edits_unsaved",
    };
    const onClose = mount();
    fireEvent.click(await screen.findByRole("button", { name: /^Apply/ }));
    const alert = await screen.findByRole("alert");
    expect(
      within(alert).getByText(/scenario_edits_unsaved/),
    ).toBeInTheDocument();
    expect(snackbar).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalled();
  });
});
