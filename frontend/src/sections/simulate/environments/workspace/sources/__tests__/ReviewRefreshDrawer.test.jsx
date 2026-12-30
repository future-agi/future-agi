import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const { default: SourcesTable } = await import("../SourcesTable");

const source = {
  source_id: "source-1",
  filename: "returns-policy.pdf",
  purpose: "policy",
  unsaved: false,
  changed_upstream: { changed_at: "2026-12-01T00:00:00Z", scenario_count: 2 },
};
const CHANGES = {
  source_id: "source-1",
  from_version: 2,
  to_version: 3,
  changed_at: "2026-12-01T00:00:00Z",
  expected_environment_version_id: "env-v4",
  changes: [
    {
      id: "change-1",
      ref: { page: 1 },
      before: "Refund within 30 days.",
      after: "Refund within 45 days.",
      scenarios: [{ scenario_key: "s-2", name: "Refund one day too late" }],
    },
  ],
  stale: [
    {
      id: "stale-1",
      scenario_key: "s-7",
      name: "Return with no receipt",
      ref: { page: 3 },
      before: "Store credit only.",
      after: "Return declined.",
    },
  ],
};
const ROUTE = "/w?tab=world";

const show = (props = {}, rows = [source]) =>
  renderWithRouter(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SourcesTable envId="env-1" sources={rows} canReview {...props} />
    </QueryClientProvider>,
    { route: ROUTE },
  );
const drawerOf = () =>
  screen
    .queryByText("Changes to returns-policy.pdf")
    ?.closest(".MuiDrawer-paper") ?? null;
const open = async () => {
  await userEvent.click(
    screen.getByRole("button", {
      name: "Review changes to returns-policy.pdf",
    }),
  );
  return drawerOf();
};

beforeEach(() => {
  axios.get.mockReset().mockResolvedValue({ data: CHANGES });
  axios.post.mockReset().mockResolvedValue({
    data: {
      environment_version: null,
      suite_version: { id: "suite-v7", label: "v7" },
    },
  });
});

describe("reviewing a changed source", () => {
  it("lists the changed rule and the stale scenario, each with what it cites", async () => {
    show();
    const drawer = await open();
    expect(await within(drawer).findByText("Page 1")).toBeVisible();
    expect(drawer).toHaveTextContent("Also updates Refund one day too late");
    expect(drawer).toHaveTextContent(
      "Page 3, which it cites, is no longer in the file.",
    );
    expect(drawer).toHaveTextContent(
      "2 of 2 selected · Saves a new environment and scenario version",
    );
  });

  it("applies only what is ticked, then closes", async () => {
    show();
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("checkbox", { name: "Update Page 1" }),
    );
    expect(drawer).toHaveTextContent("Not updated. Keeps your current text.");
    expect(drawer).toHaveTextContent(
      "1 of 2 selected · Saves a new scenario version",
    );
    await userEvent.click(
      within(drawer).getByRole("button", { name: "Apply 1 change" }),
    );
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/api/harness-environments/env-1/sources/source-1/changes/accept/",
        { accepted: ["stale-1"], expected_environment_version_id: "env-v4" },
      ),
    );
    await waitFor(() => expect(drawerOf()).toBeNull());
  });

  it("unticks a whole group at once, and can't apply nothing", async () => {
    show();
    const drawer = await open();
    await within(drawer).findByText("Page 1");
    for (const name of [
      "Update all: 1 change in the file",
      "Update all: 1 scenario out of date",
    ]) {
      // eslint-disable-next-line no-await-in-loop
      await userEvent.click(within(drawer).getByRole("checkbox", { name }));
    }
    expect(
      within(drawer).getByRole("checkbox", { name: "Update Page 1" }),
    ).not.toBeChecked();
    expect(
      within(drawer).getByRole("button", { name: "Apply changes" }),
    ).toBeDisabled();
  });

  it("keeps the drawer open and says why when saving fails", async () => {
    axios.post.mockRejectedValue({
      detail: "The environment has a newer version.",
    });
    show();
    const drawer = await open();
    await userEvent.click(
      await within(drawer).findByRole("button", { name: "Apply 2 changes" }),
    );
    expect(await within(drawer).findByRole("alert")).toHaveTextContent(
      "The environment has a newer version.",
    );
  });

  it("offers a retry when the changes don't load", async () => {
    axios.get.mockRejectedValue({ detail: "No" });
    show();
    const drawer = await open();
    expect(
      await within(drawer).findByText("Couldn't load the changes"),
    ).toBeVisible();
  });
});

describe("the Sources table", () => {
  it("offers no review for an unchanged file, or to a viewer", () => {
    show({}, [{ ...source, changed_upstream: undefined }]);
    expect(screen.queryByText("Changed")).toBeNull();
    show({ canReview: false });
    expect(screen.getByText("Changed")).toBeVisible();
    expect(screen.queryByText("Review changes")).toBeNull();
  });

  it("waits for the open draft", () => {
    show({ reviewHold: "Save or discard the current draft first." });
    expect(
      screen.getByRole("button", { name: /Review changes to/ }),
    ).toBeDisabled();
  });
});
