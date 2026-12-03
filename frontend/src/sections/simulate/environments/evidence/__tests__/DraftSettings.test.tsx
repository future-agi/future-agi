import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  endpoints: {},
}));

const { default: axios } = await import("src/utils/axios");
const { default: DraftSettings } = await import("../DraftSettings");

const ENV = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Support line",
};
const IMPORT = "22222222-2222-2222-2222-222222222222";
const BASE = `/simulate/api/harness-environments/${ENV.id}/evidence-imports/`;
const post = vi.mocked(axios.post);
const put = vi.mocked(axios.put);

const wrap = (ui: React.ReactElement) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { mutations: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

const observe = (count: number, extra = {}) => {
  const onCreated = vi.fn();
  const onBack = vi.fn();
  wrap(
    <DraftSettings
      env={ENV}
      kind="session"
      picks={{
        count,
        projectId: "p1",
        projectName: "Support prod",
        ids: Array.from({ length: count }, (_, i) => `s${i + 1}`),
        ...extra,
      }}
      onCreated={onCreated}
      onBack={onBack}
      footer={document.body}
    />,
  );
  return { onCreated, onBack };
};

const dataset = (count: number) => {
  const onCreated = vi.fn();
  wrap(
    <DraftSettings
      env={ENV}
      kind="dataset"
      picks={{
        count,
        datasetId: "d1",
        datasetName: "Support transcripts",
        rowIds: [],
        selectedAllRows: true,
        roles: { c1: "request", c2: "expected" },
      }}
      onCreated={onCreated}
      onBack={vi.fn()}
      footer={document.body}
    />,
  );
  return { onCreated };
};

beforeEach(() => {
  post.mockReset();
  put.mockReset();
});

describe("DraftSettings", () => {
  it("names the picks, the goal and the drawer's environment, with no environment picker", () => {
    observe(3);

    expect(screen.getByText("3 sessions from Observe")).toBeInTheDocument();
    expect(screen.getByText("s1, s2, s3")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Into Support line — as drafts to review before they join the suite.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Environment")).toBeNull();
    expect(
      screen.getByRole("radio", { name: "Reproduce the failure" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByRole("button", {
        name: "Create 3 drafts · reproduce the failure",
      }),
    ).toBeEnabled();
    expect(
      screen.getByText("Drafts 3 sessions in one batch. It uses credits."),
    ).toBeInTheDocument();
  });

  it("names ticked dataset rows by their count and dataset, never by their ids", () => {
    wrap(
      <DraftSettings
        env={ENV}
        kind="dataset"
        picks={{
          count: 2,
          datasetId: "d1",
          datasetName: "Support transcripts",
          rowIds: ["row-id-one", "row-id-two"],
          selectedAllRows: false,
          roles: { c1: "request" },
        }}
        onCreated={vi.fn()}
        onBack={vi.fn()}
        footer={document.body}
      />,
    );

    expect(
      screen.getByText("2 rows from Support transcripts"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/row-id-one/)).toBeNull();
  });

  it("keeps the goals that come later disabled", () => {
    observe(2);

    for (const name of ["Replay the conversation", "Pull out a common pattern"])
      expect(screen.getByRole("radio", { name })).toBeDisabled();
    expect(screen.getAllByText("Comes later")).toHaveLength(2);
  });

  it("counts two drafts a source for variations, and warns in batches of 20", () => {
    observe(15);

    fireEvent.click(screen.getByRole("radio", { name: "Make variations" }));

    expect(
      screen.getByRole("button", {
        name: "Create 30 drafts · make variations",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Drafts 30 variations of 15 sessions in 2 batches of 20. Each batch uses credits. You can stop at any time; drafts already made are kept.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the batch warning with real numbers before the click", () => {
    dataset(1284);

    expect(
      screen.getByText(
        "Drafts 1,284 rows in 65 batches of 20. Each batch uses credits. You can stop at any time; drafts already made are kept.",
      ),
    ).toBeInTheDocument();
    // A dataset row is one request: no goal to pick.
    expect(screen.queryByRole("radiogroup")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Create 1,284 drafts" }),
    ).toBeInTheDocument();
  });

  it("creates, then drafts every case, then hands over the import", async () => {
    post
      .mockResolvedValueOnce({ data: { id: IMPORT } })
      .mockResolvedValueOnce({ data: { id: IMPORT } });
    const { onCreated } = observe(2);
    fireEvent.change(screen.getByLabelText("Suite"), {
      target: { value: "Refund regressions" },
    });
    fireEvent.change(screen.getByLabelText("Tags"), {
      target: { value: "from-production, refunds ," },
    });

    fireEvent.click(
      screen.getByRole("button", {
        name: "Create 2 drafts · reproduce the failure",
      }),
    );

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post).toHaveBeenNthCalledWith(1, BASE, {
      project_id: "p1",
      source_kind: "session",
      ids: ["s1", "s2"],
      goal: "reproduce",
      starting_data: "synthetic",
      suite: "Refund regressions",
      tags: ["from-production", "refunds"],
    });
    expect(post).toHaveBeenNthCalledWith(2, `${BASE}${IMPORT}/draft/`, {
      all_pending: true,
    });
  });

  it("sends a select-all as the filter selection, not ids", async () => {
    post.mockResolvedValue({ data: { id: IMPORT } });
    const selection = {
      mode: "filter",
      source_type: "session",
      project_id: "p1",
      filter: [],
      exclude_ids: ["s9"],
    };
    observe(45, { ids: [], selection });

    fireEvent.click(
      screen.getByRole("button", {
        name: "Create 45 drafts · reproduce the failure",
      }),
    );

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const body = post.mock.calls[0][1] as Record<string, unknown>;
    expect(body.selection).toEqual(selection);
    expect(body).not.toHaveProperty("ids");
  });

  it("sends a dataset's roles and select-all, with no goal, and not from production unless ticked", async () => {
    post.mockResolvedValue({ data: { id: IMPORT } });
    dataset(12);

    fireEvent.click(screen.getByRole("button", { name: "Create 12 drafts" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const body = post.mock.calls[0][1] as Record<string, unknown>;
    expect(body).toMatchObject({
      source_kind: "dataset",
      dataset_id: "d1",
      ids: [],
      selected_all_rows: true,
      columns: { roles: { c1: "request", c2: "expected" } },
    });
    expect(body).not.toHaveProperty("goal");
    expect(body.production).toBe(false);
  });

  it("keeps a created import when drafting fails, and Retry only drafts", async () => {
    post
      .mockResolvedValueOnce({ data: { id: IMPORT } })
      .mockRejectedValueOnce({ message: "busy" })
      .mockResolvedValueOnce({ data: { id: IMPORT } });
    const { onCreated } = observe(1);

    fireEvent.click(
      screen.getByRole("button", {
        name: "Create 1 draft · reproduce the failure",
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The import is saved, but drafting didn't start.",
    );
    expect(onCreated).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post).toHaveBeenCalledTimes(3);
    expect(post.mock.calls[2][0]).toBe(`${BASE}${IMPORT}/draft/`);
  });

  it("shows a refused create inline, never as a code", async () => {
    post.mockRejectedValueOnce({
      error: "selection_too_large",
      message: "An import takes up to 2,000 sessions.",
    });
    const { onCreated } = observe(3);

    fireEvent.click(
      screen.getByRole("button", {
        name: "Create 3 drafts · reproduce the failure",
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "An import takes up to 2,000 sessions.",
    );
    expect(onCreated).not.toHaveBeenCalled();
  });

  // A 402 (credits used up) and a 429 (too many requests), as the API sends them.
  it.each([
    [
      402,
      {
        error: "usage_limit",
        message: "Your organization's AI credits are used up for this month.",
      },
    ],
    [429, { message: "Too many requests. Try again in a minute." }],
  ])(
    "says why a %s stopped drafting, under the saved line",
    async (_status, refusal) => {
      post
        .mockResolvedValueOnce({ data: { id: IMPORT } })
        .mockRejectedValueOnce(refusal);
      observe(1);

      fireEvent.click(
        screen.getByRole("button", {
          name: "Create 1 draft · reproduce the failure",
        }),
      );

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "The import is saved, but drafting didn't start. It waits in Draft imports.",
      );
      expect(alert).toHaveTextContent(refusal.message);
    },
  );

  it("goes back to the picks from Change selection", () => {
    const { onBack } = observe(2);

    fireEvent.click(screen.getByRole("button", { name: "Change selection" }));

    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("keeps Change selection shut once the import exists, so Retry can't make a second", async () => {
    post
      .mockResolvedValueOnce({ data: { id: IMPORT } })
      .mockRejectedValueOnce({ message: "busy" });
    const { onBack } = observe(1);

    fireEvent.click(
      screen.getByRole("button", {
        name: "Create 1 draft · reproduce the failure",
      }),
    );
    await screen.findByRole("button", { name: "Retry" });
    const change = screen.getByRole("button", { name: "Change selection" });
    fireEvent.click(change);

    expect(change).toBeDisabled();
    expect(onBack).not.toHaveBeenCalled();
    expect(post.mock.calls.filter(([url]) => url === BASE)).toHaveLength(1);
  });

  it("puts its one primary action in the drawer's footer", () => {
    const slot = document.createElement("div");
    document.body.appendChild(slot);
    wrap(
      <DraftSettings
        env={ENV}
        kind="session"
        picks={{ count: 1, projectId: "p1", projectName: "Support prod" }}
        onCreated={vi.fn()}
        onBack={vi.fn()}
        footer={slot}
      />,
    );

    expect(
      within(slot).getByRole("button", {
        name: "Create 1 draft · reproduce the failure",
      }),
    ).toBeInTheDocument();
    slot.remove();
  });

  it("says these rows come from production on the import, tags no dataset, and keeps the choice once created", async () => {
    post
      .mockResolvedValueOnce({ data: { id: IMPORT } })
      .mockRejectedValueOnce({ message: "busy" });
    dataset(4);

    const production = screen.getByRole("checkbox", {
      name: "From production",
    });
    fireEvent.click(production);
    expect(
      screen.getByText("Makes them regression tests. Can't be changed later."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create 4 drafts" }));

    await screen.findByRole("button", { name: "Retry" });
    expect(post.mock.calls[0][1]).toMatchObject({
      source_kind: "dataset",
      production: true,
    });
    expect(production).toBeDisabled();
    expect(put).not.toHaveBeenCalled();
  });
});
