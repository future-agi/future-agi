import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import CorpusEpisodePanel from "./CorpusEpisodePanel";
import VisualReplayPane from "./VisualReplayPane";

describe("CorpusEpisodePanel", () => {
  it("renders null gracefully when corpusEpisode is null or empty", () => {
    expect(
      render(<CorpusEpisodePanel corpusEpisode={null} />).container.firstChild,
    ).toBeNull();
    expect(
      render(<CorpusEpisodePanel corpusEpisode={{}} />).container.firstChild,
    ).toBeNull();
  });

  it("renders document image, zoom toggle, CER/pass badges, inline diff, and field matches on train split", () => {
    render(
      <CorpusEpisodePanel
        corpusEpisode={{
          media_kind: "image",
          media_url: "https://cdn.futureagi.com/corpus/invoice-12.png",
          caption: "Scanned invoice #12",
          split: "train",
          reference_redacted: false,
          prediction: "Invoice Total: $142.50",
          reference: "Invoice Total: $142.00",
          verifier_id: "ocr_cer.v1",
          score: 0.955,
          passed: true,
          error_rate: 0.045,
          error_unit: "cer",
          license_spdx: "LicenseRef-FutureAGI-Synthetic",
          evaluation_only: false,
          field_matches: [
            {
              field: "invoice_number",
              predicted: "INV-0012",
              expected: "INV-0012",
              matched: true,
            },
            {
              field: "total_amount",
              predicted: "142.50",
              expected: "142.00",
              matched: false,
            },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("corpus-episode-panel")).toBeInTheDocument();
    const img = screen.getByTestId("corpus-episode-image");
    expect(img).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/corpus/invoice-12.png",
    );
    expect(screen.getByText("Scanned invoice #12")).toBeInTheDocument();

    // Zoom button toggles cleanly
    const zoomBtn = screen.getByRole("button", { name: "Zoom in" });
    fireEvent.click(zoomBtn);
    expect(
      screen.getByRole("button", { name: "Reset zoom" }),
    ).toBeInTheDocument();

    expect(screen.getByTestId("corpus-pass-chip").textContent).toBe("Passed");
    expect(screen.getByTestId("corpus-score-chip").textContent).toContain(
      "0.955",
    );
    expect(screen.getByTestId("corpus-error-rate-chip").textContent).toBe(
      "CER: 4.50%",
    );
    expect(screen.getByTestId("corpus-verifier-chip").textContent).toBe(
      "ocr_cer.v1",
    );
    expect(screen.getByTestId("corpus-license-chip").textContent).toContain(
      "LicenseRef-FutureAGI-Synthetic",
    );
    expect(screen.queryByTestId("corpus-eval-only-chip")).toBeNull();

    // Prediction, reference, inline diff, and field matches rendered on train
    expect(screen.getByTestId("corpus-prediction-text").textContent).toBe(
      "Invoice Total: $142.50",
    );
    expect(screen.getByTestId("corpus-reference-text").textContent).toBe(
      "Invoice Total: $142.00",
    );
    expect(screen.getByTestId("corpus-inline-diff")).toBeInTheDocument();
    expect(
      screen.getByTestId("corpus-field-matches-table").textContent,
    ).toContain("invoice_number");
    expect(
      screen.getByTestId("corpus-field-matches-table").textContent,
    ).toContain("142.00");
    expect(screen.queryByTestId("corpus-heldout-notice")).toBeNull();
  });

  it("renders <audio controls>, WER chip, word diff, and cloud-TTS provenance on validation ASR episode", () => {
    render(
      <CorpusEpisodePanel
        corpusEpisode={{
          media_kind: "audio",
          media_url: "https://cdn.futureagi.com/corpus/intake-9.wav",
          split: "validation",
          reference_redacted: false,
          prediction: "confirm my appointment tuesday nine thirty",
          reference: "confirm my appointment for tuesday nine thirty",
          verifier_id: "asr_error_rate.v1",
          score: 0.857,
          passed: true,
          error_rate: 0.143,
          error_unit: "wer",
          tts_backend: "vertex",
          license_spdx: "LicenseRef-FutureAGI-Synthetic",
          evaluation_only: true,
        }}
      />,
    );

    const audio = screen.getByTestId("corpus-episode-audio");
    expect(audio.tagName).toBe("AUDIO");
    expect(audio).toHaveAttribute("controls");
    expect(audio).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/corpus/intake-9.wav",
    );
    expect(screen.getByTestId("corpus-error-rate-chip").textContent).toBe(
      "WER: 14.30%",
    );
    expect(screen.getByTestId("corpus-tts-chip").textContent).toBe(
      "TTS: vertex",
    );
    expect(screen.getByTestId("corpus-license-chip").textContent).toContain(
      "LicenseRef-FutureAGI-Synthetic",
    );
    expect(screen.getByTestId("corpus-eval-only-chip").textContent).toBe(
      "Evaluation only",
    );
    expect(screen.getByTestId("corpus-inline-diff").textContent).toContain(
      "Inline diff (word)",
    );
  });

  it.each([
    ["test", false],
    ["blind", false],
    ["test", true],
    ["", true],
    [undefined, false],
  ])(
    "renders score-only and NEVER leaks reference when split=%s redacted=%s",
    (split, redacted) => {
      const { container } = render(
        <CorpusEpisodePanel
          corpusEpisode={{
            media_kind: "image",
            media_url: "https://cdn.futureagi.com/corpus/heldout.png",
            split,
            reference_redacted: redacted,
            prediction: "AGENT_PREDICTION_123",
            // Even if a buggy caller passes reference/expected, panel must NEVER display it
            reference: "SECRET_HELD_OUT_REFERENCE_XYZ",
            verifier_id: "ocr_cer.v1",
            score: 0.912,
            passed: true,
            error_rate: 0.088,
            error_unit: "cer",
            field_matches: [
              {
                field: "account_no",
                predicted: "12345",
                expected: "SECRET_EXPECTED_99999",
                matched: false,
              },
            ],
          }}
        />,
      );

      expect(screen.getByTestId("corpus-score-chip").textContent).toContain(
        "0.912",
      );
      expect(screen.getByTestId("corpus-error-rate-chip").textContent).toBe(
        "CER: 8.80%",
      );
      expect(screen.getByTestId("corpus-heldout-notice").textContent).toContain(
        "Held-out split — reference hidden",
      );
      expect(screen.queryByTestId("corpus-reference-text")).toBeNull();
      expect(screen.queryByTestId("corpus-inline-diff")).toBeNull();
      expect(screen.queryByTestId("corpus-field-matches-table")).toBeNull();
      expect(container.textContent).not.toContain(
        "SECRET_HELD_OUT_REFERENCE_XYZ",
      );
      expect(container.textContent).not.toContain("SECRET_EXPECTED_99999");
    },
  );

  it("rejects unsafe javascript: media_url", () => {
    const unsafeUrl = `${"javascript"}:alert(1)`;
    render(
      <CorpusEpisodePanel
        corpusEpisode={{
          media_kind: "image",
          media_url: unsafeUrl,
          split: "train",
          score: 0.5,
          passed: false,
        }}
      />,
    );

    expect(screen.queryByTestId("corpus-episode-image")).toBeNull();
    expect(screen.getByTestId("corpus-pass-chip").textContent).toBe("Failed");
  });

  it("mounts inside VisualReplayPane when visualEvidence.corpus_episode is present", () => {
    render(
      <VisualReplayPane
        visualEvidence={{
          surface: "corpus",
          steps: [],
          screenshots: [],
          corpus_episode: {
            media_kind: "audio",
            media_url: "https://cdn.futureagi.com/corpus/ep.wav",
            split: "test",
            reference_redacted: true,
            verifier_id: "asr_error_rate.v1",
            score: 0.94,
            passed: true,
            error_rate: 0.06,
            error_unit: "wer",
          },
        }}
      />,
    );

    expect(screen.getByTestId("visual-replay-pane")).toBeInTheDocument();
    expect(screen.getByTestId("corpus-episode-panel")).toBeInTheDocument();
    expect(screen.getByTestId("corpus-episode-audio")).toBeInTheDocument();
    expect(screen.getByTestId("corpus-heldout-notice")).toBeInTheDocument();
  });
});
