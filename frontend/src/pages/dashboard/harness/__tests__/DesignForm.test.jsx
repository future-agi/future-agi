import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DesignForm from "../DesignForm";
import DesignProgress from "../DesignProgress";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  resume: vi.fn(),
  upload: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock("src/api/harness/releases", () => ({
  createHarnessDesign: mocks.create,
  continueHarnessDesign: mocks.resume,
  uploadHarnessDesignDocument: mocks.upload,
  useHarnessReleases: () => ({ data: [] }),
}));
vi.mock("../ReleaseGallery", () => ({
  HostedAgentDialog: () => null,
  UseReleaseDialog: () => null,
}));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));
vi.mock(
  "src/sections/simulate/environments/workspace/sources/KnowledgeBasePicker",
  () => ({
    default: ({ onPick }) => (
      <button
        type="button"
        onClick={() =>
          onPick({
            kb: { id: "kb-1", name: "Policies" },
            whole_collection: true,
          })
        }
      >
        Add Policies knowledge base
      </button>
    ),
  }),
);
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useNavigate: () => mocks.navigate,
}));

function form(template, scratch = false) {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <DesignForm template={template} scratch={scratch} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const requirements = () =>
  fireEvent.change(screen.getByLabelText("Requirements"), {
    target: { value: "Check refund eligibility using the approved policy." },
  });

const pick = (name) => {
  const file = new File(["data"], name);
  fireEvent.change(screen.getByTestId("build-files"), {
    target: { files: [file] },
  });
  return file;
};

describe("DesignForm", () => {
  beforeEach(() => Object.values(mocks).forEach((mock) => mock.mockReset()));

  it("submits the combined scratch composer with an inferred name and reviewed file preferences", async () => {
    let saved;
    mocks.create.mockImplementation(
      () =>
        new Promise((resolve) => {
          saved = resolve;
        }),
    );
    mocks.upload.mockResolvedValue({ id: "doc-17" });
    form(null, true);
    const description =
      "Customer asks for a refund and the agent checks purchase history";
    fireEvent.change(
      screen.getByRole("textbox", { name: /describe the flow/i }),
      { target: { value: description } },
    );
    fireEvent.change(screen.getByTestId("describe-files"), {
      target: { files: [new File(["policy"], "returns.pdf")] },
    });
    const policy = await screen.findByLabelText("Use returns.pdf as policy");
    expect(screen.getByText(/· Reference/)).toBeInTheDocument();
    fireEvent.click(policy);
    expect(screen.getByText(/· Policy/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Channel")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Replace with stand-ins")).toBeChecked();
    fireEvent.click(screen.getByLabelText("Keep as is"));
    fireEvent.click(screen.getByRole("button", { name: "Build environment" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "Refund desk",
          requirements: description,
          personal_data_mode: "keep",
          source_selection: {
            document_ids: ["doc-17"],
            document_purposes: { "doc-17": "policy" },
            knowledge_base: [],
          },
        }),
      ),
    );
    // From scratch the builder decides the type.
    expect(mocks.create.mock.calls[0][0]).not.toHaveProperty("modality");
    expect(screen.getByLabelText(/Environment name/)).toBeDisabled();
    expect(
      screen.getByRole("textbox", { name: /describe the flow/i }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Select Knowledge Base" }),
    ).toBeDisabled();
    expect(policy).toBeDisabled();
    expect(screen.getByLabelText("Keep as is")).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: "Remove returns.pdf" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("progressbar", { name: "Reading returns.pdf" }),
    ).toBeVisible();
    await act(async () => saved({ job: { job_id: "scratch-doc" } }));
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/scratch-doc",
    );
  });

  it("starts a source-free scratch design without parking it for review", async () => {
    mocks.create.mockResolvedValue({ job: { job_id: "source-free-job" } });
    form();
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Support desk" },
    });
    requirements();
    fireEvent.click(screen.getByRole("button", { name: "Design environment" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith({
        name: "Support desk",
        requirements: "Check refund eligibility using the approved policy.",
        modality: "chat",
        idempotency_key: expect.any(String),
      }),
    );
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/source-free-job",
    );
  });

  it("starts a real design from the canonical template and uploaded document", async () => {
    const documentId = "9e3b1f4a-2c6d-4e8f-a0b1-c2d3e4f5a6b7";
    const suiteId = "17be9639-4157-4b75-9d52-7675b8aa7ecb";
    let finish;
    mocks.upload.mockImplementation((_file, { onProgress }) => {
      onProgress(42);
      return new Promise((resolve) => {
        finish = resolve;
      });
    });
    mocks.create.mockResolvedValue({ job: { job_id: "real-job" } });

    form({ name: "Support desk", suites: [{ id: suiteId, name: "Base" }] });
    requirements();
    const pdf = pick("refund-policy.pdf");
    expect(mocks.upload).toHaveBeenCalledWith(
      pdf,
      expect.objectContaining({
        signal: expect.any(AbortSignal),
        onProgress: expect.any(Function),
      }),
    );
    const submit = screen.getByRole("button", { name: "Customize" });
    expect(submit).toBeDisabled();
    expect(
      screen.getByRole("progressbar", { name: "Uploading refund-policy.pdf" }),
    ).toHaveAttribute("aria-valuenow", "42");
    await act(async () => finish({ id: documentId, name: pdf.name }));
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith({
        name: "Support desk (customized)",
        requirements: "Check refund eligibility using the approved policy.",
        modality: "chat",
        template_suite_id: suiteId,
        source_selection: {
          document_ids: [documentId],
          document_purposes: {},
          knowledge_base: [],
        },
        idempotency_key: expect.any(String),
      }),
    );
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/real-job",
    );
  });

  it("aborts the in-flight request when its file is removed and retries a failed request", async () => {
    mocks.upload.mockImplementationOnce(() => new Promise(() => {}));
    mocks.upload.mockRejectedValueOnce({ statusCode: 503 });
    mocks.upload.mockResolvedValueOnce({ id: "uploaded-id" });
    form();

    pick("cancel.pdf");
    const { signal } = mocks.upload.mock.calls[0][1];
    fireEvent.click(
      screen.getByRole("button", { name: /(?:cancel|remove).*cancel.pdf/i }),
    );
    expect(signal.aborted).toBe(true);
    pick("retry.csv");
    fireEvent.click(
      await screen.findByRole("button", { name: /retry.*retry.csv/i }),
    );
    await waitFor(() => expect(mocks.upload).toHaveBeenCalledTimes(3));
    expect(mocks.upload.mock.calls[1][0]).toBe(mocks.upload.mock.calls[2][0]);
  });

  it("starts scratch design review with a policy upload and Knowledge Base snapshot", async () => {
    const documentId = "76469425-7b3d-40f9-8146-dd2f318345f0";
    mocks.upload.mockResolvedValue({ id: documentId });
    mocks.create.mockResolvedValue({
      job: {
        job_id: "review-job",
        metadata: { source_review: { id: "review-1", state: "ready" } },
      },
    });
    form();
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Refunds" },
    });
    requirements();
    pick("policy.pdf");
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Use policy.pdf as policy" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Select Knowledge Base" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Add Policies knowledge base" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Design environment" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith(
        expect.objectContaining({
          source_selection: {
            document_ids: [documentId],
            document_purposes: { [documentId]: "policy" },
            knowledge_base: [
              { kind: "knowledge_base", kb_id: "kb-1", whole_collection: true },
            ],
          },
        }),
      ),
    );
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/review-job",
    );
  });

  it("shows nothing once the design is finished", () => {
    const { container } = render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <DesignProgress
            job={{
              job_id: "done-job",
              metadata: {
                design: {},
                design_result: {
                  environment: { name: "refund_desk", digest: "sha256:abc" },
                  suite: { scenarios: 10 },
                },
              },
            }}
            stage="completed"
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("continues a server-paused design and opens the next hosted job", async () => {
    mocks.resume.mockResolvedValue({ job: { job_id: "resumed-job" } });
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <DesignProgress
            job={{ job_id: "waiting-job", metadata: { design: {} } }}
            stage="failed"
            failure={{ code: "design_waiting" }}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    await waitFor(() =>
      expect(mocks.resume).toHaveBeenCalledWith("waiting-job", {
        idempotency_key: expect.any(String),
      }),
    );
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/resumed-job",
    );
  });

  it("routes synthetic modalities through the unified scratch DesignForm with no SynthesisFields silo", async () => {
    mocks.create.mockResolvedValue({ job: { job_id: "ocr-unified-job" } });
    form(null, true);

    const modalityInput = screen.getByTestId("scratch-modality-input");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Environment type" }));
    fireEvent.click(screen.getByRole("option", { name: "OCR & Documents" }));
    expect(modalityInput).toHaveValue("ocr_document");

    // Silo SynthesisFields controls must not exist.
    expect(screen.queryByTestId("synthesis-fields")).toBeNull();
    expect(screen.queryByTestId("synthesis-count-input")).toBeNull();
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();

    fireEvent.change(
      screen.getByRole("textbox", { name: /describe the flow/i }),
      {
        target: {
          value:
            "Extract GSTIN and line items from scanned invoices with VOID stamps and torn corners.",
        },
      },
    );
    fireEvent.click(screen.getByRole("button", { name: "Build environment" }));

    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith(
        expect.objectContaining({
          modality: "ocr_document",
          requirements:
            "Extract GSTIN and line items from scanned invoices with VOID stamps and torn corners.",
          idempotency_key: expect.any(String),
        }),
      ),
    );
    expect(mocks.create.mock.calls[0][0]).not.toHaveProperty("synthesis");
  });

  it("submits Speech & ASR through the standard DesignForm channel without synthesis payload", async () => {
    mocks.create.mockResolvedValue({ job: { job_id: "asr-unified-job" } });
    form();

    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Clinic ASR" },
    });
    requirements();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Channel" }));
    fireEvent.click(screen.getByRole("option", { name: "Speech & ASR" }));

    expect(screen.queryByTestId("synthesis-fields")).toBeNull();
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Design environment" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith({
        name: "Clinic ASR",
        requirements: "Check refund eligibility using the approved policy.",
        modality: "speech_asr",
        idempotency_key: expect.any(String),
      }),
    );
    expect(mocks.create.mock.calls[0][0]).not.toHaveProperty("synthesis");
  });
});
