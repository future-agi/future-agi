import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DesignForm from "./DesignForm";
import SynthesisFields, {
  SYNTHESIS_COUNT_DEFAULT,
  SYNTHESIS_DOMAINS,
  SYNTHESIS_TTS_PROVIDERS,
  buildSynthesisPayload,
  defaultSynthesisFor,
  isValidSynthesisCount,
} from "./SynthesisFields";
import {
  BUILD_FILES_ACCEPT,
  readAsOf,
} from "src/sections/simulate/environments/buildDrawer/forms/shared/buildFiles";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock("src/api/harness/releases", () => ({
  createHarnessDesign: mocks.create,
  useHarnessReleases: () => ({ data: [] }),
}));
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => ({ data: { hostedRunnerReady: true } }),
}));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));
vi.mock(
  "src/sections/simulate/environments/buildDrawer/forms/shared/BuildSourceFields",
  () => ({
    default: () => null,
  }),
);
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useNavigate: () => mocks.navigate,
}));

function openSelectAndGetOptionTexts(labelText) {
  const trigger = screen.getByLabelText(labelText);
  fireEvent.mouseDown(trigger);
  const listbox = screen.getByRole("listbox");
  const options = within(listbox).getAllByRole("option");
  return { listbox, options, labels: options.map((opt) => opt.textContent) };
}

describe("SynthesisFields", () => {
  beforeEach(() => {
    mocks.create.mockReset();
    mocks.navigate.mockReset();
  });

  it("renders nothing for non-synthetic modalities", () => {
    const onChange = vi.fn();
    expect(
      render(
        <SynthesisFields
          modality="chat"
          value={{}}
          onChange={onChange}
        />,
      ).container.firstChild,
    ).toBeNull();
    expect(
      render(
        <SynthesisFields
          modality="voice"
          value={{}}
          onChange={onChange}
        />,
      ).container.firstChild,
    ).toBeNull();
  });

  it.each([
    [
      "ocr_document",
      [
        "Invoice",
        "Receipt",
        "Table",
        "KYC form",
        "Article",
        "Bank statement",
        "LaTeX sheet",
        "Indic letter",
      ],
    ],
    [
      "speech_asr",
      [
        "Clinic intake",
        "Pharmacy refill",
        "Banking IVR",
        "Logistics",
        "Hinglish support",
      ],
    ],
    [
      "multimodal_vqa",
      ["Charts", "UI screens", "Mixed", "Design briefs", "Watercolour briefs"],
    ],
    ["procedural_sim", ["PortSim", "AirOps", "Wordle", "Cards"]],
  ])("exposes dynamic domain options for %s", (modality, expectedLabels) => {
    const onChange = vi.fn();
    render(
      <SynthesisFields
        modality={modality}
        value={defaultSynthesisFor(modality)}
        onChange={onChange}
      />,
    );

    const { labels } = openSelectAndGetOptionTexts("Domain");
    expect(labels).toEqual(expectedLabels);
    expect(SYNTHESIS_DOMAINS[modality].map((d) => d.label)).toEqual(
      expectedLabels,
    );
  });

  it("shows TTS provider selector ONLY for speech_asr and excludes OpenAI and ElevenLabs", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <SynthesisFields
        modality="ocr_document"
        value={defaultSynthesisFor("ocr_document")}
        onChange={onChange}
      />,
    );
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();
    expect(screen.queryByLabelText("TTS provider")).toBeNull();

    rerender(
      <SynthesisFields
        modality="multimodal_vqa"
        value={defaultSynthesisFor("multimodal_vqa")}
        onChange={onChange}
      />,
    );
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();

    rerender(
      <SynthesisFields
        modality="procedural_sim"
        value={defaultSynthesisFor("procedural_sim")}
        onChange={onChange}
      />,
    );
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();

    rerender(
      <SynthesisFields
        modality="speech_asr"
        value={defaultSynthesisFor("speech_asr")}
        onChange={onChange}
      />,
    );
    expect(screen.getByTestId("synthesis-tts-section")).toBeTruthy();
    expect(screen.getByTestId("synthesis-tts-policy-note").textContent).toMatch(
      /evaluation-only/i,
    );

    const { labels } = openSelectAndGetOptionTexts("TTS provider");
    expect(labels).toEqual([
      "Platform default (Vertex / Cartesia)",
      "Vertex TTS",
      "Gemini TTS",
      "Cartesia",
    ]);
    expect(SYNTHESIS_TTS_PROVIDERS.map((provider) => provider.value)).toEqual([
      "auto",
      "vertex",
      "gemini",
      "cartesia",
    ]);
    for (const label of labels) {
      expect(label.toLowerCase()).not.toContain("eleven");
      expect(label.toLowerCase()).not.toContain("openai");
    }
    for (const provider of SYNTHESIS_TTS_PROVIDERS) {
      expect(provider.value.toLowerCase()).not.toContain("eleven");
      expect(provider.value.toLowerCase()).not.toContain("openai");
    }
  });

  it("omits allow_training_with_cloud_tts and excludes tts_backend for non-speech modalities", () => {
    const ocrPayload = buildSynthesisPayload("ocr_document", {
      domain: "invoice",
      count: 50,
      tts_backend: "vertex",
      allow_training_with_cloud_tts: true,
    });
    expect(ocrPayload).not.toHaveProperty("tts_backend");
    expect(ocrPayload).not.toHaveProperty("allow_training_with_cloud_tts");

    const vqaPayload = buildSynthesisPayload("multimodal_vqa", {
      domain: "charts",
      count: 25,
      tts_backend: "cartesia",
      allow_training_with_cloud_tts: true,
    });
    expect(vqaPayload).not.toHaveProperty("tts_backend");
    expect(vqaPayload).not.toHaveProperty("allow_training_with_cloud_tts");

    const speechPayload = buildSynthesisPayload("speech_asr", {
      domain: "clinic_intake",
      count: 25,
      tts_backend: "openai",
      allow_training_with_cloud_tts: true,
    });
    expect(speechPayload.tts_backend).toBe("auto");
    expect(speechPayload).not.toHaveProperty("allow_training_with_cloud_tts");
  });

  it("enforces bounded task count validation (default 100, min 1, max 2000)", () => {
    expect(SYNTHESIS_COUNT_DEFAULT).toBe(100);
    expect(isValidSynthesisCount(1)).toBe(true);
    expect(isValidSynthesisCount(100)).toBe(true);
    expect(isValidSynthesisCount(2000)).toBe(true);
    expect(isValidSynthesisCount(0)).toBe(false);
    expect(isValidSynthesisCount(-10)).toBe(false);
    expect(isValidSynthesisCount(2001)).toBe(false);
    expect(isValidSynthesisCount(10.5)).toBe(false);
    expect(isValidSynthesisCount("")).toBe(false);

    const onChange = vi.fn();
    const { rerender } = render(
      <SynthesisFields
        modality="ocr_document"
        value={{ ...defaultSynthesisFor("ocr_document"), count: 100 }}
        onChange={onChange}
      />,
    );
    const countInput = screen.getByTestId("synthesis-count-input");
    expect(countInput.value).toBe("100");
    expect(countInput).toHaveAttribute("aria-invalid", "false");

    rerender(
      <SynthesisFields
        modality="ocr_document"
        value={{ ...defaultSynthesisFor("ocr_document"), count: 2500 }}
        onChange={onChange}
      />,
    );
    expect(screen.getByTestId("synthesis-count-input")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(
      screen.getByText(/between 1 and 2000/i),
    ).toBeInTheDocument();
  });

  it("accepts style-only png/jpg/jpeg/wav files in BUILD_FILES_ACCEPT", () => {
    for (const ext of [".png", ".jpg", ".jpeg", ".wav"]) {
      expect(BUILD_FILES_ACCEPT.split(",")).toContain(ext);
    }
    expect(readAsOf("invoice-sample.png")).toBe("Style sample");
    expect(readAsOf("receipt.jpg")).toBe("Style sample");
    expect(readAsOf("scan.jpeg")).toBe("Style sample");
    expect(readAsOf("clinic-call.wav")).toBe("Style sample");
  });

  it("wires synthetic modalities and synthesis payload into DesignForm submission", async () => {
    mocks.create.mockResolvedValue({ job: { job_id: "synth-asr-job" } });
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <DesignForm />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Clinic ASR Benchmark" },
    });
    fireEvent.change(screen.getByLabelText("Requirements"), {
      target: { value: "Generate clinic intake speech utterances in English and Hindi." },
    });

    // Verify all 6 modalities are listed in Channel dropdown and select Speech & ASR
    fireEvent.mouseDown(screen.getByLabelText("Channel"));
    const channelListbox = screen.getByRole("listbox");
    expect(
      within(channelListbox)
        .getAllByRole("option")
        .map((opt) => opt.textContent),
    ).toEqual([
      "Chat",
      "Voice",
      "OCR & Documents",
      "Speech & ASR",
      "Multimodal & Charts",
      "Procedural Sim",
    ]);
    fireEvent.click(
      within(channelListbox).getByRole("option", {
        name: "Speech & ASR",
      }),
    );

    expect(screen.getByTestId("synthesis-fields")).toBeInTheDocument();
    expect(screen.getByTestId("synthesis-tts-section")).toBeInTheDocument();

    // Out-of-bounds task count disables submit
    fireEvent.change(screen.getByTestId("synthesis-count-input"), {
      target: { value: "5000" },
    });
    expect(
      screen.getByRole("button", { name: "Design environment" }),
    ).toBeDisabled();

    // Valid task count re-enables submit
    fireEvent.change(screen.getByTestId("synthesis-count-input"), {
      target: { value: "250" },
    });
    const submitBtn = screen.getByRole("button", {
      name: "Design environment",
    });
    expect(submitBtn).toBeEnabled();

    fireEvent.click(submitBtn);
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "Clinic ASR Benchmark",
          modality: "speech_asr",
          synthesis: {
            domain: "clinic_intake",
            count: 250,
            difficulty: "mixed",
            languages: ["en"],
            perturb_profile: "clean",
            tts_backend: "auto",
          },
          idempotency_key: expect.any(String),
        }),
      ),
    );
  });

  it("exposes synthetic modality selection and synthesis payload in scratch DesignForm", async () => {
    mocks.create.mockResolvedValue({ job: { job_id: "synth-scratch-job" } });
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <DesignForm scratch />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("synthesis-fields")).toBeNull();
    fireEvent.mouseDown(screen.getByLabelText("Environment type"));
    const listbox = screen.getByRole("listbox");
    expect(
      within(listbox)
        .getAllByRole("option")
        .map((opt) => opt.textContent),
    ).toEqual([
      "Auto (chat or voice)",
      "OCR & Documents",
      "Speech & ASR",
      "Multimodal & Charts",
      "Procedural Sim",
    ]);
    fireEvent.click(
      within(listbox).getByRole("option", { name: "OCR & Documents" }),
    );

    expect(screen.getByTestId("synthesis-fields")).toBeInTheDocument();
    expect(screen.queryByTestId("synthesis-tts-section")).toBeNull();

    fireEvent.change(screen.getByLabelText(/Environment name/), {
      target: { value: "Invoice OCR Scratch" },
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: /describe the flow/i }),
      { target: { value: "Extract invoice line items in English." } },
    );
    fireEvent.change(screen.getByTestId("synthesis-count-input"), {
      target: { value: "25" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Build environment" }));
    await waitFor(() =>
      expect(mocks.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "Invoice OCR Scratch",
          modality: "ocr_document",
          synthesis: {
            domain: "invoice",
            count: 25,
            difficulty: "mixed",
            languages: ["en"],
            perturb_profile: "clean",
          },
          idempotency_key: expect.any(String),
        }),
      ),
    );
  });
});
