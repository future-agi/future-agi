import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SourcesSection from "../SourcesSection";
import WorkspaceDraftBar from "../../drafts/WorkspaceDraftBar";
import { validateContractedResponse } from "src/api/contracts/openapi-contract";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  upload: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({ default: api }));
vi.mock("src/api/harness/releases", async (original) => ({
  ...(await original()),
  uploadHarnessDesignDocument: api.upload,
}));
const access = vi.hoisted(() => ({ canEdit: true }));
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => access,
}));
vi.mock("../KnowledgeBasePicker", () => ({
  default: ({ onPick }) => (
    <button
      type="button"
      onClick={() =>
        onPick({
          kb: { id: "kb-1", name: "Guides" },
          files: [{ id: "ready-file" }],
        })
      }
    >
      Add a ready KB file
    </button>
  ),
}));

function mount(
  state,
  withDraft = false,
  inline = false,
  env = { id: "env-1" },
) {
  return render(
    <MemoryRouter
      initialEntries={[{ pathname: "/env", search: "?tab=world", state }]}
    >
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: {
              queries: { retry: false },
            },
          })
        }
      >
        {(inline || withDraft) && (
          <WorkspaceDraftBar
            env={{ id: "env-1", versioning: { enabled: true } }}
          />
        )}
        <SourcesSection env={env} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const indexPath = "/simulate/api/harness-source-reviews/";
const reviewPath = `${indexPath}review-1/`;
const storageKey = "harness-environment-source-review:env-1";
const basis = {
  environment_version_id: "env-v1",
  draft: { id: null, revision: 0 },
};
const scope = {
  kind: "environment",
  id: "env-1",
  schema_digest: "sha256:schema",
  ...basis,
};
const ready = {
  id: "review-1",
  state: "ready",
  revision: 3,
  scope,
  draft_digest: "sha256:prepared",
  preview: {
    draft_digest: "sha256:prepared",
    sources: [
      {
        filename: "orders.csv",
        pin: { source_id: "orders", role: "seed_records" },
      },
      {
        filename: "policy.pdf",
        pin: { source_id: "policy", role: "policy" },
        statements: [
          {
            statement_id: "statement-1",
            page: 2,
            text: "Refunds are allowed for 15 days.",
          },
        ],
      },
    ],
    proposals: {
      field_mappings: [
        {
          source_id: "orders",
          mapping: {
            source_field: "email",
            target_field: "email",
            personal_data: true,
            is_stable_id: true,
          },
        },
      ],
      policy_rules: [
        {
          rule_id: "rule-1",
          statement_id: "statement-1",
          kind: "required_behavior",
          check_type: "contains",
          status: "supported",
          title: "Responses must include “15 days”",
        },
      ],
    },
  },
};
const needsTable = {
  ...ready,
  state: "needs_repair",
  revision: 2,
  draft_digest: null,
  preview: { destination_tables: ["orders", "departments"] },
};
const reading = {
  ...ready,
  state: "reading",
  revision: 1,
  draft_digest: null,
  preview: {},
};
let serverReview;
let currentBasis;
let sources;

afterEach(() => vi.useRealTimers());

beforeEach(() => {
  sessionStorage.clear();
  access.canEdit = true;
  serverReview = null;
  currentBasis = basis;
  sources = [];
  api.upload.mockReset();
  api.post.mockReset();
  api.get.mockReset().mockImplementation(async (path) => ({
    data: path.endsWith("/drafts/review/")
      ? {
          drafts: { environment: { id: "draft-1", revision: 1 } },
          changes: [
            {
              id: "file:policy",
              kind: "file",
              key: "policy.pdf",
              piece: "environment",
              action: "added",
              summary: "Add policy.pdf",
              decision: "accepted",
              sources: [],
              fields: [],
              patch: [],
              depends_on: [],
              revalidate: [],
            },
          ],
        }
      : path.endsWith("/capabilities/")
        ? currentBasis
        : path === reviewPath
          ? serverReview
          : { draft: Boolean(sources.length), sources },
  }));
});

const pickFiles = (files) =>
  fireEvent.change(screen.getByTestId("build-files"), { target: { files } });

describe("SourcesSection", () => {
  it("validates the scenario generation envelope and its citation array", () => {
    const reviewId = "3646e7d3-b8fe-46f4-aab9-fd666246f879";
    const generation = {
      id: "c5fc6a4c-5cb0-479b-8c4e-ca734315ea2b",
      review_id: reviewId,
      source_digest: "sha256:snapshot",
      error: null,
    };
    const expectValid = (data) => {
      const validation = validateContractedResponse({
        config: {
          method: "get",
          url: `${indexPath}${reviewId}/scenario-generation/`,
        },
        status: 200,
        data,
      });
      expect(
        validation,
        JSON.stringify(validation.error?.details),
      ).toMatchObject({
        ok: true,
      });
      expect(validation.skipped).toBeUndefined();
    };
    expectValid({
      ...generation,
      state: "queued",
      generated_scenarios: [],
      suite_draft: null,
    });
    expectValid({
      ...generation,
      state: "failed",
      error: "source_generation_unsealed",
      generated_scenarios: [],
      suite_draft: null,
      failed_before_generation: true,
    });
    expectValid({
      ...generation,
      state: "completed",
      generated_scenarios: [
        {
          scenario_key: "refund-window",
          name: "Refund review",
          citations: [{ source_id: "approved-source", page: 2 }],
        },
      ],
      suite_draft: { id: "47afcb70-ec98-4f5e-9be6-aa36dcc2cb50", revision: 1 },
    });
  });

  it("a PDF upload waits for Read files, sends a ticked PDF as policy and keeps the same request on a transport retry", async () => {
    api.upload.mockImplementation(async (file, { onProgress }) => {
      onProgress(42);
      return { id: `uploaded-${file.name}` };
    });
    api.post
      .mockRejectedValueOnce(new Error("The request timed out"))
      .mockImplementationOnce(async () => {
        serverReview = ready;
        return { data: ready };
      })
      .mockImplementationOnce(async () => {
        serverReview = { ...ready, state: "accepted", revision: 4 };
        sources = [
          {
            source_id: "orders",
            filename: "orders.csv",
            unsaved: true,
            purpose: "seed_records",
          },
        ];
        return { data: serverReview };
      });
    const view = mount();
    const add = screen.getByRole("button", { name: "Add source" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(
      screen.queryByRole("checkbox", { name: "Use PDFs as policy rules" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: /Upload files/ }));
    const csv = new File(["email\nalice@example.test"], "orders.csv");
    const policy = new File(["15-day policy"], "policy.pdf");
    pickFiles([csv, policy]);
    // A batch with a PDF waits for the policy choice before it is read.
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Use policy.pdf as policy" }),
    );
    expect(api.post).not.toHaveBeenCalled();
    expect(screen.getByText("Policy · graded during design")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Read files" }));
    expect(await screen.findByText("The request timed out")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(
      await screen.findByRole("checkbox", { name: /must include “15 days”/ }),
    ).toBeInTheDocument();

    const [, body] = api.post.mock.calls[0];
    expect(body).toEqual({
      scope: {
        kind: "environment",
        id: "env-1",
        environment_version_id: "env-v1",
        expected_draft: basis.draft,
      },
      document_ids: ["uploaded-orders.csv", "uploaded-policy.pdf"],
      document_purposes: { "uploaded-policy.pdf": "policy" },
      knowledge_base: [],
      idempotency_key: expect.any(String),
    });
    expect(api.post).toHaveBeenNthCalledWith(2, indexPath, body);
    expect(api.upload).toHaveBeenNthCalledWith(
      1,
      csv,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(api.upload).toHaveBeenNthCalledWith(2, policy, expect.anything());

    view.unmount();
    mount();
    // A checkable rule starts ticked.
    expect(
      await screen.findByRole("checkbox", { name: /must include “15 days”/ }),
    ).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: /Add \d+ changes?/ }));
    expect(
      await screen.findByText("Source review accepted."),
    ).toBeInTheDocument();
    expect(await screen.findByText("Draft")).toBeInTheDocument();
    expect(api.post).toHaveBeenNthCalledWith(
      3,
      `${reviewPath}accept/`,
      expect.objectContaining({
        expected_revision: 3,
        expected_draft_digest: "sha256:prepared",
        expected_schema_digest: "sha256:schema",
        idempotency_key: expect.any(String),
        decisions: expect.objectContaining({
          record_reviews: [
            expect.objectContaining({
              personal_data_mode: "synthetic_replace",
            }),
          ],
          policy_reviews: [
            expect.objectContaining({
              rules: [expect.objectContaining({ decision: "accepted" })],
            }),
          ],
        }),
      }),
    );
    expect(api.post).toHaveBeenCalledTimes(3);
  });

  it("an upload without PDFs starts the review at once", async () => {
    api.upload.mockImplementation(async (file) => ({
      id: `uploaded-${file.name}`,
    }));
    api.post.mockImplementation(async () => {
      serverReview = ready;
      return { data: ready };
    });
    mount();
    const add = screen.getByRole("button", { name: "Add source" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    fireEvent.click(screen.getByRole("menuitem", { name: /Upload files/ }));
    pickFiles([new File(["email\nalice@example.test"], "orders.csv")]);
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledExactlyOnceWith(
        indexPath,
        expect.objectContaining({ document_ids: ["uploaded-orders.csv"] }),
      ),
    );
    expect(screen.queryByRole("button", { name: "Read files" })).toBeNull();
  });

  it("polls a reading review after reload and cancels with the server revision", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    sessionStorage.setItem(storageKey, reading.id);
    serverReview = reading;
    api.post.mockImplementation(async () => {
      serverReview = { ...needsTable, state: "cancelled", revision: 3 };
      return { data: serverReview };
    });
    mount();
    expect(await screen.findByText("Reading sources…")).toBeInTheDocument();
    serverReview = needsTable;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(
      await screen.findByRole(
        "combobox",
        { name: "Scenario data table" },
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(sessionStorage.getItem(storageKey)).toBeNull());
    expect(api.post).toHaveBeenCalledExactlyOnceWith(`${reviewPath}cancel/`, {
      expected_revision: 2,
      expected_draft_digest: null,
    });
  });

  it("reprepares the same review after reload without resending files", async () => {
    sessionStorage.setItem(storageKey, needsTable.id);
    serverReview = needsTable;
    api.post
      .mockRejectedValueOnce(new Error("The request timed out"))
      .mockImplementationOnce(async () => {
        serverReview = ready;
        return { data: ready };
      });
    mount();
    const table = await screen.findByRole("combobox", {
      name: "Scenario data table",
    });
    const prepare = screen.getByRole("button", {
      name: "Prepare for this table",
    });
    expect(prepare).toBeDisabled();
    fireEvent.mouseDown(table);
    fireEvent.click(screen.getByRole("option", { name: "orders" }));
    fireEvent.click(prepare);
    expect(
      await screen.findByText("The request timed out"),
    ).toBeInTheDocument();
    fireEvent.click(prepare);
    expect(await screen.findByText("orders.csv")).toBeInTheDocument();
    const repair = {
      expected_revision: 2,
      target_table: "orders",
      idempotency_key: expect.any(String),
    };
    expect(api.post).toHaveBeenNthCalledWith(
      1,
      `${reviewPath}reprepare/`,
      repair,
    );
    expect(api.post.mock.calls[0]).toEqual(api.post.mock.calls[1]);
    expect(api.upload).not.toHaveBeenCalled();
  });

  it("automatically prepares a selection from the Knowledge Base page", async () => {
    api.post.mockImplementation(async () => {
      serverReview = ready;
      return { data: ready };
    });
    mount({
      environmentSourceSelection: { kb_id: "kb-1", file_ids: ["ready-file"] },
    });
    await screen.findByRole("checkbox", { name: /must include “15 days”/ });
    expect(api.post).toHaveBeenCalledExactlyOnceWith(
      indexPath,
      expect.objectContaining({
        knowledge_base: [
          { kind: "knowledge_base", kb_id: "kb-1", file_ids: ["ready-file"] },
        ],
      }),
    );
  });

  it("upload off: Add source is disabled and the backend reason shows under the header", async () => {
    currentBasis = { ...basis, upload: { enabled: false, reason: "R" } };
    mount();
    expect(await screen.findByText("R")).toBeVisible();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });

  it("upload off after a failed build: says the build didn't finish, not the backend reason", async () => {
    currentBasis = { ...basis, upload: { enabled: false, reason: "R" } };
    mount(undefined, false, false, { id: "env-1", buildStatus: "failed" });
    expect(await screen.findByText(/The build didn't finish/)).toBeVisible();
    expect(screen.queryByText("R")).toBeNull();
  });

  it("upload off: a Knowledge base selection from the KB page sends no review", async () => {
    currentBasis = { ...basis, upload: { enabled: false, reason: "R" } };
    mount({
      environmentSourceSelection: { kb_id: "kb-1", file_ids: ["ready-file"] },
    });
    expect(await screen.findByText("R")).toBeVisible();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("opens a saved file and shows only that file's accepted review and citations", async () => {
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        purpose: "policy",
        visibility: "agent_visible",
        review_id: "review-1",
        unsaved: false,
      },
    ];
    serverReview = {
      ...ready,
      state: "accepted",
      scenario_generation: {
        state: "completed",
        generated_scenarios: [
          {
            scenario_key: "refund",
            name: "Refund request at day 15",
            citations: [{ source_id: "policy", page: 2 }],
          },
          {
            scenario_key: "orders",
            name: "Different source case",
            citations: [{ source_id: "orders", row: 1 }],
          },
        ],
      },
    };
    const fallback = api.get.getMockImplementation();
    api.get.mockImplementation((path) =>
      path.endsWith("/scenario-generation/")
        ? Promise.resolve({ data: serverReview.scenario_generation })
        : fallback(path),
    );
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "policy.pdf" }));
    expect(
      await screen.findByText("Refunds are allowed for 15 days."),
    ).toBeVisible();
    expect(
      screen.getByText("Agent reads it").nextElementSibling,
    ).toHaveTextContent("Yes");
    expect(
      screen.getByText("Used as", { selector: "dt" }).nextElementSibling,
    ).toHaveTextContent("Rules");
    fireEvent.click(screen.getByRole("tab", { name: "Used by" }));
    expect(await screen.findByText("Refund request at day 15")).toBeVisible();
    expect(screen.queryByText("Different source case")).toBeNull();
    expect(screen.getByText("Page 2")).toBeVisible();
  });

  it("lists a rule the person unticked as a reference passage in the saved file", async () => {
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        purpose: "policy",
        review_id: "review-1",
        used_by: [],
        unsaved: false,
      },
    ];
    const [records, policy] = ready.preview.sources;
    serverReview = {
      ...ready,
      state: "accepted",
      preview: {
        ...ready.preview,
        sources: [records, { ...policy, accepted_rule_ids: [] }],
      },
    };
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "policy.pdf" }));
    expect(
      await screen.findByText("Refunds are allowed for 15 days."),
    ).toBeVisible();
    expect(screen.getByText("Reference passages")).toBeVisible();
  });

  it("displays KB passage locations and the original link without rendering cached excerpts", async () => {
    const origin = { kind: "knowledge_base", kb_id: "kb-1" };
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        purpose: "reference",
        review_id: "review-1",
        unsaved: false,
        origin,
      },
    ];
    serverReview = {
      ...ready,
      state: "accepted",
      preview: {
        ...ready.preview,
        sources: [
          {
            ...ready.preview.sources[1],
            origin,
            statements: [
              { page: 1, statement_id: "one", text: "Private original quote" },
              { page: 1, statement_id: "two" },
            ],
          },
        ],
      },
    };
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "policy.pdf" }));
    expect(await screen.findByText("Page 1 · 2 passages")).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Read the original in Knowledge Base" }),
    ).toHaveAttribute("href", "/dashboard/knowledge/kb-1");
    expect(screen.queryByText("Private original quote")).toBeNull();
  });
  it("shows the accepted mapping and actual rejected row reason in file details", async () => {
    const file = {
      source_id: "orders",
      filename: "orders.csv",
      purpose: "seed_records",
      review_id: "review-1",
      unsaved: false,
      visibility: "agent_visible",
      updated_at: "2026-11-26T01:00:00Z",
      rejected_count: 1,
    };
    sources = [file];
    serverReview = {
      ...ready,
      state: "accepted",
      preview: {
        ...ready.preview,
        sources: [
          {
            ...ready.preview.sources[0],
            row_count: 2,
            fields: [{ source_field: "order_id", inferred_type: "string" }],
            accepted_mappings: [
              {
                source_field: "order_id",
                target_field: "order_number",
                data_type: "string",
                is_stable_id: true,
              },
            ],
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
    fireEvent.click(await screen.findByRole("button", { name: "orders.csv" }));
    expect(await screen.findByText(/Found 3 cells, expected 2/)).toBeVisible();
    expect(screen.getByText("1 rejected row.")).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Mapping" }));
    expect(screen.getByText("Accepted field mappings")).toBeVisible();
    expect(screen.getByText(/order_id → order_number/)).toBeVisible();
    expect(screen.queryByText(/email → email/)).toBeNull();
  });

  it("opens a build-from-scratch checkpoint through its owning design without polling environment generation", async () => {
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        purpose: "reference",
        review_id: "review-1",
        review_owner_id: "design-1",
        used_by: [
          {
            scenario_key: "return-filing",
            name: "File a return",
            citations: [{ source_id: "policy", page: 2 }],
          },
        ],
        unsaved: false,
      },
    ];
    serverReview = {
      ...ready,
      state: "accepted",
      scope: { id: "design-1", kind: "design" },
    };
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "policy.pdf" }));
    expect(
      await screen.findByText("Refunds are allowed for 15 days."),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Used by" }));
    expect(screen.getByText("File a return")).toBeVisible();
    expect(
      api.get.mock.calls.some(([path]) =>
        path.endsWith("/scenario-generation/"),
      ),
    ).toBe(false);
  });

  it("shows accepted sources immediately and surfaces generation failure while the drawer is closed", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    sessionStorage.setItem(storageKey, ready.id);
    let generation = { id: "gen", state: "queued" };
    serverReview = {
      ...ready,
      state: "accepted",
      scenario_generation: generation,
    };
    const fallback = api.get.getMockImplementation();
    api.get.mockImplementation((path) =>
      path.endsWith("/scenario-generation/")
        ? Promise.resolve({ data: generation })
        : fallback(path),
    );
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: "Close", exact: true }),
    );
    expect(
      await screen.findByRole("button", { name: "orders.csv" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Save or discard the current draft before adding another source.",
      ),
    ).toBeVisible();
    generation = {
      ...generation,
      state: "failed",
      error: "source_writer_failed",
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(
      await screen.findByText(
        "Scenario generation failed. Open the source review to retry.",
        {},
        { timeout: 3500 },
      ),
    ).toBeVisible();
  });

  it("explains a missing world snapshot without offering to retry the writer", async () => {
    sessionStorage.setItem(storageKey, ready.id);
    const generation = {
      id: "gen",
      state: "failed",
      error: "source_world_snapshot_missing",
    };
    serverReview = {
      ...ready,
      state: "accepted",
      scenario_generation: generation,
    };
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        review_id: ready.id,
        unsaved: true,
      },
    ];
    const fallback = api.get.getMockImplementation();
    api.get.mockImplementation(async (path) => {
      if (path.endsWith("/scenario-generation/")) return { data: generation };
      if (path.endsWith("/drafts/"))
        return {
          data: {
            environment: { id: "draft-1", parent_id: "env-v1", revision: 1 },
            suite: null,
          },
        };
      if (path.endsWith("/sources/"))
        return {
          data: {
            sources,
            draft: true,
            generation_review_id: ready.id,
            scenario_generation: generation,
          },
        };
      return fallback(path);
    });
    mount(undefined, false, true);
    const drawer = await screen.findByRole("dialog", {
      name: "Review proposed changes",
    });
    expect(
      await within(drawer).findByText(
        /This environment was built before uploaded sources were supported/,
      ),
    ).toBeVisible();
    expect(
      within(drawer).queryByRole("button", { name: "Retry generation" }),
    ).toBeNull();
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Close", exact: true }),
    );
    expect(
      await screen.findByText(
        /This environment was built before uploaded sources were supported/,
      ),
    ).toBeVisible();
    fireEvent.click(
      await screen.findByRole("button", { name: "Review and save" }),
    );
    const changes = await screen.findByRole("dialog", {
      name: "Review changes",
    });
    expect(
      await within(changes).findByText(
        /This environment was built before uploaded sources were supported/,
      ),
    ).toBeVisible();
  });

  it("recovers a failed generation after reload, keeps Save held and retries the existing review", async () => {
    sources = [
      {
        source_id: "policy",
        filename: "policy.pdf",
        purpose: "policy",
        review_id: "review-1",
        unsaved: true,
      },
    ];
    let generation = {
      id: "generation-1",
      state: "failed",
      error: "source_writer_failed",
    };
    serverReview = {
      ...ready,
      state: "accepted",
      receipt: { draft: { id: "draft-1", revision: 1 } },
      scenario_generation: generation,
    };
    const fallback = api.get.getMockImplementation();
    api.get.mockImplementation((path) => {
      if (path.endsWith("/scenario-generation/"))
        return Promise.resolve({ data: generation });
      if (path.endsWith("/drafts/"))
        return Promise.resolve({
          data: {
            environment: { id: "draft-1", parent_id: "env-v1", revision: 1 },
            suite: null,
          },
        });
      if (path.endsWith("/sources/"))
        return Promise.resolve({
          data: {
            sources,
            draft: true,
            scenario_generation: generation,
            generation_review_id: "review-1",
          },
        });
      return fallback(path);
    });
    api.post.mockImplementation(async () => {
      generation = { ...generation, state: "queued", error: null };
      return { data: generation };
    });
    mount(undefined, false, true);
    fireEvent.click(
      await screen.findByRole("button", { name: "Review and save" }),
    );
    expect(
      await screen.findByRole("button", { name: /^Save version\./ }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("Sources added")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Close", exact: true }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Review sources" }),
    );
    expect(
      await screen.findByText(/scenario writer could not finish/),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry generation" }));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledExactlyOnceWith(
        reviewPath + "scenario-generation/",
        {},
      ),
    );
  });

  // Only a generation refused before any paid call leaves the scenario edits savable.
  it.each([
    ["source_generation_unsealed", true, false],
    ["source_generation_unsealed", false, true],
    ["source_writer_failed", false, true],
  ])(
    "a failed generation (%s, failed before generation: %s) holds Save: %s",
    async (error, before, held) => {
      const failure = { error, failed_before_generation: before };
      sources = [
        {
          source_id: "policy",
          filename: "policy.pdf",
          purpose: "policy",
          review_id: "review-1",
          unsaved: true,
        },
      ];
      const generation = { id: "generation-1", state: "failed", ...failure };
      serverReview = {
        ...ready,
        state: "accepted",
        receipt: { draft: { id: "draft-1", revision: 1 } },
        scenario_generation: generation,
      };
      const fallback = api.get.getMockImplementation();
      api.get.mockImplementation(async (path) => {
        if (path.endsWith("/scenario-generation/")) return { data: generation };
        if (path.endsWith("/drafts/"))
          return {
            data: {
              environment: { id: "draft-1", parent_id: "env-v1", revision: 1 },
              suite: { id: "suite-1", parent_id: "suite-v1", revision: 1 },
            },
          };
        if (path.endsWith("/sources/"))
          return {
            data: {
              sources,
              draft: true,
              scenario_generation: generation,
              generation_review_id: "review-1",
            },
          };
        return fallback(path);
      });
      mount(undefined, false, true);
      fireEvent.click(
        await screen.findByRole("button", { name: "Review and save" }),
      );
      const notReady =
        "Prepare the sources again or discard the draft before saving.";
      if (held) {
        expect(
          await screen.findByRole("button", { name: /^Save version\./ }),
        ).toHaveAttribute("aria-disabled", "true");
        expect(screen.getAllByText(notReady).length).toBeGreaterThan(0);
      } else {
        await waitFor(() =>
          expect(
            screen.getByRole("button", { name: "Save version", exact: true }),
          ).not.toHaveAttribute("aria-disabled"),
        );
        expect(screen.queryByText(notReady)).toBeNull();
      }
      expect(api.post).not.toHaveBeenCalled();
    },
  );

  it("explains why records without a matching field cannot be added", async () => {
    sessionStorage.setItem(storageKey, ready.id);
    serverReview = {
      ...ready,
      preview: {
        ...ready.preview,
        proposals: { ...ready.preview.proposals, field_mappings: [] },
      },
    };
    mount();
    expect(
      await screen.findByText(/No fields in orders.csv match/),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: /Add \d+ changes?/ }),
    ).toBeDisabled();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("blocks an older Environment basis and permits cancelling the stale review", async () => {
    sessionStorage.setItem(storageKey, ready.id);
    serverReview = ready;
    currentBasis = { ...basis, environment_version_id: "env-v2" };
    mount();
    expect(
      await screen.findByText(/The Environment changed/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Add \d+ changes?/ }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
    expect(api.post).not.toHaveBeenCalled();
  });

  it("holds Save through generation and shows grounded scenarios with source citations", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    sessionStorage.setItem(storageKey, ready.id);
    let generation = { id: "generation-1", state: "queued" };
    serverReview = {
      ...ready,
      state: "accepted",
      receipt: { draft: { id: "draft-1", revision: 1 } },
      scenario_generation: generation,
    };
    const fallback = api.get.getMockImplementation();
    api.get.mockImplementation(async (path) => {
      if (path === `${reviewPath}scenario-generation/`)
        return { data: generation };
      if (path.endsWith("/drafts/")) {
        return {
          data: {
            environment: { id: "draft-1", parent_id: "env-v1", revision: 1 },
            suite:
              generation.state === "completed"
                ? { id: "suite-1", parent_id: "suite-v1", revision: 1 }
                : null,
          },
        };
      }
      return fallback(path);
    });
    mount(undefined, true);
    expect(
      await screen.findByText("Scenario generation is queued."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close", exact: true }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Review and save" }),
    );
    expect(
      await screen.findByRole("button", { name: /^Save version\./ }),
    ).toHaveAttribute("aria-disabled", "true");

    generation = {
      ...generation,
      state: "completed",
      suite_draft: { id: "suite-1", revision: 1 },
      generated_scenarios: [
        {
          scenario_key: "refund-window",
          name: "Refund within the approved 15-day window",
          citations: [{ source_id: "policy", page: 2 }],
        },
      ],
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(
      await within(
        screen.getByRole("dialog", { name: /review changes/i }),
      ).findByText(
        "Refund within the approved 15-day window",
        {},
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save version", exact: true }),
      ).not.toHaveAttribute("aria-disabled"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Close", exact: true }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Review sources" }),
    );
    expect(await screen.findByText("policy.pdf · Page 2")).toBeInTheDocument();
    expect(api.post).not.toHaveBeenCalled();
  });
});

describe("SourcesSection: a Knowledge base file that changed", () => {
  const changed = (reviewHold = null) => ({
    source_id: "kb-policy",
    filename: "Refund policy.md",
    purpose: "policy",
    unsaved: false,
    changed_upstream: {
      upstream_file_id: "file-2",
      changed_at: "2026-12-30T10:00:00Z",
      review_hold: reviewHold,
    },
  });
  const reviewButton = () =>
    screen.queryByRole("button", {
      name: "Review changes to Refund policy.md",
    });

  it("shows Changed and opens Review changes for an editor", async () => {
    sources = [changed()];
    mount();
    expect(await screen.findByText("Changed")).toBeInTheDocument();
    expect(reviewButton()).toBeEnabled();
  });

  it("greys out Review changes with a tooltip while a draft is open", async () => {
    sources = [changed("draft_open")];
    mount();
    expect(await screen.findByText("Changed")).toBeInTheDocument();
    const button = reviewButton();
    expect(button).toBeDisabled();
    fireEvent.mouseOver(button.parentElement);
    expect(
      await screen.findByText("Save or discard the current draft first."),
    ).toBeInTheDocument();
  });

  it("shows only Changed to a viewer", async () => {
    access.canEdit = false;
    sources = [changed()];
    mount();
    expect(await screen.findByText("Changed")).toBeInTheDocument();
    expect(reviewButton()).toBeNull();
  });

  it("shows only Changed to an editor on a locked environment", async () => {
    sources = [changed()];
    render(
      <MemoryRouter>
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <SourcesSection env={{ id: "env-1" }} locked />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    expect(await screen.findByText("Changed")).toBeInTheDocument();
    expect(reviewButton()).toBeNull();
  });

  it("hides the label on a row the server did not flag", async () => {
    sources = [{ ...changed(), changed_upstream: null }];
    mount();
    expect(await screen.findByText("Refund policy.md")).toBeInTheDocument();
    expect(screen.queryByText("Changed")).toBeNull();
    expect(reviewButton()).toBeNull();
  });
});
