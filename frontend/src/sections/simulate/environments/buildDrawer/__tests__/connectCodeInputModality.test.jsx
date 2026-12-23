import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "src/utils/test-utils";
import { apiPath } from "src/api/contracts/api-surface";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import { draftToPreflightPayload } from "src/api/simulate-environments/preflightPayload";
import { MODALITY } from "../../agentTypes";

const mockNavigate = vi.hoisted(() => vi.fn());
const mockSnackbar = vi.hoisted(() => vi.fn());
const preflightHarnessJob = vi.hoisted(() => vi.fn());
const createHarnessJob = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mockSnackbar,
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));
vi.mock("src/api/harness/harness", async (importOriginal) => ({
  ...(await importOriginal()),
  preflightHarnessJob,
  createHarnessJob,
  harnessIdempotencyKey: () => "idem-modality-1",
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false, isOSS: true, mode: "oss" }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleError: () => false,
    handleUpgradeClick: vi.fn(),
    handleDismiss: vi.fn(),
  }),
}));
const buildSources = vi.hoisted(() => ({
  uploads: {
    files: [],
    done: [],
    uploading: [],
    failed: [],
    add: () => {},
    remove: () => {},
  },
  knowledge: [],
  setKnowledge: () => {},
  policy: {},
  setPolicy: () => {},
  selection: undefined,
  blocked: false,
  clear: () => {},
  addKnowledge: () => {},
  addKnowledgeSelection: () => {},
  removeKnowledge: () => {},
}));
vi.mock("../forms/shared/useBuildSources", () => ({
  default: () => buildSources,
}));
vi.mock("../../store/useEnvironmentsStore", () => ({
  useEnvironmentsStore: () => vi.fn(),
}));
vi.mock("src/api/agents/agentConnect", () => ({
  useStartScan: () => ({ mutate: vi.fn(), isPending: false }),
  useAgentScan: () => ({
    data: null,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
  useConnectAgent: () => ({ mutate: vi.fn(), isPending: false }),
  useStopReplacedScan: () => vi.fn(),
  useStopScan: () => vi.fn(),
}));
vi.mock("src/sections/agent-playground/connect/GitHubConnectFlow", () => ({
  default: () => <div data-testid="github-flow" />,
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve([]),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const { default: ConnectCodeForm } = await import("../forms/ConnectCodeForm");

const repoDraft = (over = {}) => ({
  kind: "repo",
  provider: "github",
  value: "acme/invoice-agent",
  ref: "main",
  visibility: "public",
  installationId: null,
  egress: null,
  secretFiles: [],
  ...over,
});

const uploadDraft = (over = {}) => ({
  kind: "upload",
  folderName: "invoice-agent",
  archive_artifact_id: "11111111-1111-4111-8111-111111111111",
  egress: null,
  secretFiles: [],
  ...over,
});

describe("draftToPreflightPayload — input_modality", () => {
  it("omits input_modality when unset or 'auto' so existing payloads stay clean", () => {
    for (const draft of [
      repoDraft(),
      repoDraft({ inputModality: "auto" }),
      uploadDraft(),
      uploadDraft({ inputModality: "auto" }),
    ]) {
      const { payload } = draftToPreflightPayload(draft);
      expect(payload.metadata).not.toHaveProperty("input_modality");
    }
  });

  it.each(["text", "ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim"])(
    "forwards explicit input_modality=%s into metadata and passes OpenAPI validation",
    (modality) => {
      for (const draft of [
        repoDraft({ inputModality: modality }),
        uploadDraft({ inputModality: modality }),
      ]) {
        const { payload } = draftToPreflightPayload(draft);
        expect(payload.metadata.input_modality).toBe(modality);
        for (const template of [
          "/simulate/api/harness-jobs/",
          "/simulate/api/harness-jobs/preflight/",
        ]) {
          const check = validateContractedRequestConfig({
            url: apiPath(template),
            method: "post",
            data: payload,
          });
          expect(check.error).toBeUndefined();
          expect(check.ok).toBe(true);
        }
      }
    },
  );
});

describe("ConnectCodeForm — Agent input chip and override", () => {
  beforeEach(() => {
    sessionStorage.clear();
    preflightHarnessJob.mockReset();
    createHarnessJob.mockReset();
    mockSnackbar.mockReset();
    mockNavigate.mockReset();
  });

  const seedPickedGitHub = () => {
    sessionStorage.setItem(
      "environments.build.github.form",
      JSON.stringify({
        picked: {
          name: "Invoice Extractor",
          entry: "extract.py",
          source: {
            repository: "acme/invoice-agent",
            ref: "main",
            visibility: "public",
          },
          envNames: [],
          requiredEnvNames: [],
        },
        form: {
          name: "Invoice Extractor",
          entry: "extract.py",
          values: {},
          extra: [],
          egress: "",
          secretFiles: [],
          scenarioCount: 10,
          observabilityEnabled: false,
          inputModality: "auto",
        },
      }),
    );
  };

  it("displays detected_input_modality chip using MODALITY labels and forwards dropdown override", async () => {
    seedPickedGitHub();
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: true,
      state: "connected",
      detected_input_modality: "ocr_document",
      checks: [{ id: "source", status: "passed", missing: [] }],
      rejected: [],
      credentials: {
        scanned_files: 3,
        detected_connectors: [],
        requirements: [],
        credential_choices: [],
        probe: [],
      },
    });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <ConnectCodeForm kind="github" item={{ id: "github" }} />
      </QueryClientProvider>,
    );

    // Before preflight runs, shows Auto chip.
    expect(screen.getByTestId("agent-input-detected-chip")).toHaveTextContent(
      "Agent input: Auto",
    );

    // Run preflight: auto omits input_modality from payload, and chip updates to OCR & Documents.
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));

    await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(1));
    expect(preflightHarnessJob.mock.calls[0][0].metadata).not.toHaveProperty(
      "input_modality",
    );

    await waitFor(() =>
      expect(screen.getByTestId("agent-input-detected-chip")).toHaveTextContent(
        `Agent input: ${MODALITY.ocr_document.label}`,
      ),
    );

    // Open override dropdown and pick Speech & ASR.
    const modalitySection = screen.getByTestId("agent-input-modality-section");
    const selectTrigger = within(modalitySection).getByRole("combobox");
    fireEvent.mouseDown(selectTrigger);
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("Auto (detected)")).toBeInTheDocument();
    expect(within(listbox).getByText("Text / Chat")).toBeInTheDocument();
    expect(within(listbox).getByText(MODALITY.ocr_document.label)).toBeInTheDocument();
    expect(within(listbox).getByText(MODALITY.speech_asr.label)).toBeInTheDocument();
    expect(within(listbox).getByText(MODALITY.multimodal_vqa.label)).toBeInTheDocument();
    expect(within(listbox).getByText(MODALITY.procedural_sim.label)).toBeInTheDocument();

    fireEvent.click(within(listbox).getByText(MODALITY.speech_asr.label));

    // Re-run preflight: override is forwarded in metadata.input_modality.
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));

    await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(2));
    expect(preflightHarnessJob.mock.calls[1][0].metadata.input_modality).toBe(
      "speech_asr",
    );
  });
});
