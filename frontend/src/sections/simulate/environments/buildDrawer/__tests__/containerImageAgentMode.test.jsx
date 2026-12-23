import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { MODALITY } from "../../agentTypes";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  axiosPost: vi.fn(),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mocks.navigate };
});

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/releases", () => ({
  HARNESS_RELEASES_KEY: ["harness-releases"],
  useHarnessReleases: () => ({ data: [], isLoading: false }),
  createHarnessAdaptation: vi.fn(),
  useHarnessReleaseFit: () => ({}),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: (...args) => mocks.axiosPost(...args),
  },
}));

vi.mock("src/api/simulate-environments/containerImageWorlds", async (orig) => {
  const actual = await orig();
  return {
    ...actual,
    _actualInspectImageWorld: actual.inspectImageWorld,
    _actualBuildImageWorld: actual.buildImageWorld,
    inspectImageWorld: vi.fn(),
    getImageWorld: vi.fn(),
    listImageWorlds: vi.fn(),
    reviewImageWorld: vi.fn(),
    buildImageWorld: vi.fn(),
  };
});

const {
  _actualInspectImageWorld,
  _actualBuildImageWorld,
  inspectImageWorld,
  getImageWorld,
  buildImageWorld,
} = await import("src/api/simulate-environments/containerImageWorlds");
const { default: ContainerImageForm } = await import(
  "../starts/ContainerImageForm"
);

const IMAGE_DIGEST = `sha256:${"b".repeat(64)}`;
const PINNED_AGENT_IMAGE = `ghcr.io/acme/invoice-agent@${IMAGE_DIGEST}`;

const AGENT_CANDIDATES = [
  {
    protocol: "cli_subprocess",
    method: "POST",
    path: null,
    port: null,
    field_name: null,
    detected_input_modality: "text",
    command: ["python", "/app/run.py", "{ALK_MEDIA_PATH}"],
    confidence: 0.45,
  },
  {
    protocol: "http_multipart",
    method: "POST",
    path: "/extract",
    port: 8080,
    field_name: "document",
    detected_input_modality: "ocr_document",
    command: [],
    confidence: 0.92,
  },
];

const AGENT_INSPECTION_RESPONSE = {
  id: "img-agent-1",
  name: "invoice_agent",
  image_ref: PINNED_AGENT_IMAGE,
  resolved_image_digest: IMAGE_DIGEST,
  runtime: "sqlite_rest",
  purpose: "agent",
  agent_contract_candidates: AGENT_CANDIDATES,
  agent_contract: null,
  input_modality: null,
  status: "inspected",
  tables: [],
  tools: [],
  personal_data: [],
  relationships: [],
  reviews: {
    tables: false,
    tools: false,
    personal_data: false,
    relationships: false,
  },
  checks: {},
  check_details: {},
  not_read: [],
};

function renderForm(props = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={queryClient}>
      <ContainerImageForm {...props} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  inspectImageWorld.mockReset();
  getImageWorld.mockReset();
  buildImageWorld.mockReset();
  mocks.navigate.mockReset();
  mocks.axiosPost.mockReset();
});

afterEach(() => {
  sessionStorage.clear();
});

describe("ContainerImageForm — world vs agent purpose toggle", () => {
  it("defaults to world mode and toggles cleanly to agent mode with shared MODALITY labels", async () => {
    renderForm();

    const worldRadio = screen.getByRole("radio", {
      name: /Simulate the world this image serves/i,
    });
    const agentRadio = screen.getByRole("radio", {
      name: /Test the agent in this image/i,
    });

    expect(worldRadio).toBeChecked();
    expect(agentRadio).not.toBeChecked();
    expect(
      screen.queryByTestId("container-image-input-modality-section"),
    ).toBeNull();

    // Switch to agent mode -> Input modality selector appears with shared MODALITY labels.
    fireEvent.click(agentRadio);
    expect(agentRadio).toBeChecked();

    const modalitySection = screen.getByTestId(
      "container-image-input-modality-section",
    );
    const modalitySelect = within(modalitySection).getByRole("combobox");
    expect(modalitySelect).toHaveTextContent("Auto (detected)");

    fireEvent.mouseDown(modalitySelect);
    const listbox = await screen.findByRole("listbox");
    expect(within(listbox).getByText("Auto (detected)")).toBeInTheDocument();
    expect(within(listbox).getByText("Text / Chat")).toBeInTheDocument();
    expect(
      within(listbox).getByText(MODALITY.ocr_document.label),
    ).toBeInTheDocument();
    expect(
      within(listbox).getByText(MODALITY.speech_asr.label),
    ).toBeInTheDocument();
    expect(
      within(listbox).getByText(MODALITY.multimodal_vqa.label),
    ).toBeInTheDocument();
    expect(
      within(listbox).getByText(MODALITY.procedural_sim.label),
    ).toBeInTheDocument();
  });

  it("passes purpose='agent' on inspect, auto-selects top candidate & detected modality, and forwards selection on build", async () => {
    inspectImageWorld.mockResolvedValueOnce(AGENT_INSPECTION_RESPONSE);
    buildImageWorld.mockResolvedValueOnce({
      job: { job_id: "job-agent-42" },
    });

    renderForm();

    fireEvent.click(
      screen.getByRole("radio", { name: /Test the agent in this image/i }),
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_AGENT_IMAGE },
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: "Environment name (optional)" }),
      { target: { value: "invoice_agent" } },
    );

    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    await waitFor(() => expect(inspectImageWorld).toHaveBeenCalledTimes(1));
    expect(inspectImageWorld).toHaveBeenCalledWith({
      image_ref: PINNED_AGENT_IMAGE,
      runtime: "auto",
      name: "invoice_agent",
      purpose: "agent",
    });

    // Detected agent contract candidates card renders both candidates.
    const card = await screen.findByTestId("agent-contract-candidates-card");
    expect(within(card).getByText("POST :8080/extract")).toBeInTheDocument();
    expect(within(card).getByText("http_multipart")).toBeInTheDocument();
    expect(within(card).getByText("field: document")).toBeInTheDocument();
    expect(within(card).getByText("92% confidence")).toBeInTheDocument();
    expect(
      within(card).getByText("python /app/run.py {ALK_MEDIA_PATH}"),
    ).toBeInTheDocument();
    expect(within(card).getByText("cli_subprocess")).toBeInTheDocument();
    expect(within(card).getByText("45% confidence")).toBeInTheDocument();

    // Highest-confidence candidate (index 1: 0.92 > 0.45) is auto-selected.
    const candidate0Radio = within(
      screen.getByTestId("agent-contract-candidate-0"),
    ).getByRole("radio");
    const candidate1Radio = within(
      screen.getByTestId("agent-contract-candidate-1"),
    ).getByRole("radio");
    expect(candidate1Radio).toBeChecked();
    expect(candidate0Radio).not.toBeChecked();

    // Input modality auto-updated to the top candidate's detected_input_modality (OCR & Documents).
    const modalitySection = screen.getByTestId(
      "container-image-input-modality-section",
    );
    expect(within(modalitySection).getByRole("combobox")).toHaveTextContent(
      MODALITY.ocr_document.label,
    );

    // Build button is enabled directly without world-schema review checkboxes.
    const buildBtn = screen.getByRole("button", { name: "Build environment" });
    expect(buildBtn).toBeEnabled();

    // Switch candidate to CLI subprocess and override modality to Speech & ASR.
    fireEvent.click(candidate0Radio);
    expect(candidate0Radio).toBeChecked();

    fireEvent.mouseDown(within(modalitySection).getByRole("combobox"));
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(within(listbox).getByText(MODALITY.speech_asr.label));

    fireEvent.click(buildBtn);

    await waitFor(() => expect(buildImageWorld).toHaveBeenCalledTimes(1));
    expect(buildImageWorld).toHaveBeenCalledWith("img-agent-1", {
      name: "invoice_agent",
      purpose: "agent",
      input_modality: "speech_asr",
      agent_contract: AGENT_CANDIDATES[0],
    });
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-agent-42",
    );
  });

  it("forwards explicit purpose, input_modality, and agent_contract in containerImageWorlds API client", async () => {
    mocks.axiosPost.mockResolvedValue({ data: { id: "img-agent-1" } });

    await _actualInspectImageWorld({
      image_ref: PINNED_AGENT_IMAGE,
      runtime: "auto",
      name: "invoice_agent",
      purpose: "agent",
      input_modality: "ocr_document",
    });

    expect(mocks.axiosPost).toHaveBeenNthCalledWith(
      1,
      "/simulate/api/harness-image-worlds/inspect/",
      {
        image_ref: PINNED_AGENT_IMAGE,
        runtime: "auto",
        name: "invoice_agent",
        purpose: "agent",
        input_modality: "ocr_document",
      },
    );

    await _actualBuildImageWorld("img-agent-1", {
      name: "invoice_agent",
      purpose: "agent",
      agent_contract: AGENT_CANDIDATES[1],
      input_modality: "ocr_document",
    });

    expect(mocks.axiosPost).toHaveBeenNthCalledWith(
      2,
      "/simulate/api/harness-image-worlds/img-agent-1/build/",
      {
        name: "invoice_agent",
        purpose: "agent",
        agent_contract: AGENT_CANDIDATES[1],
        input_modality: "ocr_document",
      },
    );
  });
});
