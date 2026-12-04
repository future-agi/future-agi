import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BUILD_TAB from "./fixtures/buildTabRequests.json";
import {
  render as baseRender,
  cleanup,
  fireEvent,
  screen,
  waitFor,
} from "src/utils/test-utils";

/*
  The drawer must send exactly what the old Build tab sent. The tab's requests
  were recorded from its panels (fixtures/buildTabRequests.json), last from
  dev's panels when environments started sending credential values write-only
  with preflight and create instead of exchanging them for secret refs. Each case fills the drawer's form with the values
  the recording used, runs preflight (and, for the repo, the build), and
  compares what it sends with the recording.
*/

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

const documentId = "76469425-7b3d-40f9-8146-dd2f318345f0";
vi.mock("src/api/harness/releases", async (original) => ({
  ...(await original()),
  uploadHarnessDesignDocument: async () => ({ id: documentId }),
}));

vi.mock("src/api/harness/harness", () => ({
  preflightHarnessJob: vi.fn(),
  storeHarnessSecretValues: vi.fn(),
  createHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-test",
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
  uploadHarnessSource: vi.fn(),
}));

const {
  preflightHarnessJob,
  storeHarnessSecretValues,
  createHarnessJob,
  uploadHarnessSource,
} = await import("src/api/harness/harness");
const { default: RepoForm } = await import("../forms/RepoForm");
const { default: UploadForm } = await import("../forms/UploadForm");
const { resetEnvironmentsStore } = await import(
  "../../store/useEnvironmentsStore"
);

const PASS = {
  ready_to_submit: true,
  credentials: {
    scanned_files: 2,
    detected_connectors: [],
    requirements: [],
    credential_choices: [],
    probe: [],
  },
};

const render = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};
const change = (el, value) => fireEvent.change(el, { target: { value } });
const box = (name) => screen.getByRole("textbox", { name });

// Runs one side and returns what it sent.
async function capture(ui, fill) {
  resetEnvironmentsStore();
  preflightHarnessJob.mockClear();
  storeHarnessSecretValues.mockClear();
  createHarnessJob.mockClear();
  const view = render(ui);
  await fill(view);
  fireEvent.change(screen.getByTestId("build-files"), {
    target: { files: [new File(["Order status facts"], "reference.txt")] },
  });
  fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
  await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(1));
  const go = await screen.findByRole("button", { name: "Review sources" });
  await waitFor(() => expect(go).toBeEnabled());
  fireEvent.click(go);
  await waitFor(() => expect(createHarnessJob).toHaveBeenCalledTimes(1));
  expect(preflightHarnessJob.mock.calls[0][0]).not.toHaveProperty(
    "source_selection",
  );
  const [{ source_selection: sourceSelection, ...create }, key] =
    createHarnessJob.mock.calls[0];
  expect(sourceSelection).toEqual({
    document_ids: [documentId],
    document_purposes: {},
    knowledge_base: [],
  });
  expect(create).toEqual(preflightHarnessJob.mock.calls[0][0]);
  const sent = {
    preflight: preflightHarnessJob.mock.calls[0],
    secrets: storeHarnessSecretValues.mock.calls,
    create: [create, key],
  };
  cleanup();
  return sent;
}

beforeEach(() => {
  preflightHarnessJob.mockReset();
  preflightHarnessJob.mockResolvedValue(PASS);
  storeHarnessSecretValues.mockReset();
  storeHarnessSecretValues.mockImplementation(async (values) => ({
    secret_refs: Object.fromEntries(
      Object.keys(values).map((k) => [k, `ref-${k}`]),
    ),
  }));
  createHarnessJob.mockReset();
  createHarnessJob.mockResolvedValue({ job: { job_id: "job-1" } });
  uploadHarnessSource.mockReset();
  uploadHarnessSource.mockResolvedValue({
    source_id: "src-1",
    file_count: 1,
    total_bytes: 12,
    name: "agent",
  });
});
afterEach(cleanup);

describe("the drawer sends what the Build tab sent", () => {
  it("GitHub: private repo with every field, through to the build", async () => {
    const values = {
      repo: "https://github.com/acme/agent",
      branch: "release",
      entry: "src/main.py",
      install: "42",
      env: "OPENAI_API_KEY=sk-test\nLOG_LEVEL=info",
      egress: "api.example.com",
      scenarios: "25",
      parallel: "3",
    };
    const drawer = await capture(<RepoForm />, async () => {
      change(box("Repository link"), values.repo);
      change(box("Branch or tag"), values.branch);
      change(box("Entry path (optional)"), values.entry);
      fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
      expect(
        await screen.findByText(/code builds need a single agent/i),
      ).toBeInTheDocument();
      expect(preflightHarnessJob).not.toHaveBeenCalled();
      change(box("Entry path (optional)"), "");
      fireEvent.click(screen.getByRole("button", { name: "Private" }));
      change(box("GitHub App installation ID"), values.install);
      change(box("Environment values"), values.env);
      change(box("Additional egress domains"), values.egress);
      change(box("Scenarios to generate"), values.scenarios);
      fireEvent.click(
        screen.getByRole("checkbox", { name: "Enable observability" }),
      );
      change(box("Parallel worlds"), values.parallel);
    });
    expect(drawer.preflight).toEqual(BUILD_TAB.github.preflight);
    expect(drawer.secrets).toEqual(BUILD_TAB.github.secrets);
    expect(drawer.create).toEqual(BUILD_TAB.github.create);
  });

  it("Upload: folder, entry file and values", async () => {
    const file = new File(["print(1)"], "main.py", { type: "text/x-python" });
    Object.defineProperty(file, "webkitRelativePath", {
      value: "agent/main.py",
    });
    const pick = (container) =>
      fireEvent.change(
        container.querySelector('input[type="file"][multiple]'),
        { target: { files: [file] } },
      );
    const drawer = await capture(<UploadForm />, async ({ container }) => {
      pick(container);
      await waitFor(() => expect(box("Entry file")).toBeInTheDocument());
      await waitFor(() => expect(uploadHarnessSource).toHaveBeenCalled());
      fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
      expect(
        await screen.findByText(/code builds need a single agent/i),
      ).toBeInTheDocument();
      expect(preflightHarnessJob).not.toHaveBeenCalled();
      change(box("Entry file"), "");
      change(box("Additional egress domains"), "api.example.com");
    });
    expect(drawer.preflight).toEqual(BUILD_TAB.upload.preflight);
  });
});

describe("a browser environment's sites", () => {
  it("are sent with preflight and create, apart from the egress domains", async () => {
    const drawer = await capture(
      <RepoForm />,
      () => {
        change(box("Repository link"), "https://github.com/acme/agent");
        change(box("Additional egress domains"), "api.example.com");
        change(box("Browser sites"), "shop.example.com, login.example.com");
      },
      { build: true },
    );
    const [preflight] = drawer.preflight;
    const [created] = drawer.create;
    for (const body of [preflight, created]) {
      expect(body.browser).toEqual({
        allowed_sites: ["shop.example.com", "login.example.com"],
      });
      expect(body.security.allowed_egress_domains).toEqual(["api.example.com"]);
    }
  });

  it("suggests host names alone, never a wildcard", () => {
    render(<RepoForm />);
    expect(box("Browser sites").getAttribute("placeholder")).not.toContain(
      "*.",
    );
  });

  it("are left out when the field is empty", async () => {
    const drawer = await capture(<RepoForm />, () => {
      change(box("Repository link"), "https://github.com/acme/agent");
    });
    expect("browser" in drawer.preflight[0]).toBe(false);
  });
});
