import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import CorpusEpisodeMedia from "./CorpusEpisodeMedia";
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
    expect(audio).toHaveAttribute("preload", "metadata");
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

  it("renders multi-page switcher with Prev/Next, page pills, synchronized Zoom modal keyboard nav, compact mode, unsafe URL filtering, and row-change reset", () => {
    const pages = [
      {
        page_number: 1,
        url: "https://cdn.futureagi.com/doc/page-1.png",
        mime: "image/png",
        kind: "image",
      },
      {
        page_number: 2,
        url: "https://cdn.futureagi.com/doc/page-2.png",
        mime: "image/png",
        kind: "image",
      },
      {
        page_number: 3,
        url: "https://cdn.futureagi.com/doc/page-3.png",
        mime: "image/png",
        kind: "image",
      },
    ];

    const { rerender } = render(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: pages[0].url,
          caption: "Multi-page invoice",
          media_pages: pages,
        }}
      />,
    );

    // Initial state: Page 1 of 3, Prev disabled, Next enabled.
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 1 of 3",
    );
    expect(screen.getByTestId("corpus-episode-image")).toHaveAttribute(
      "src",
      pages[0].url,
    );
    expect(screen.getByTestId("corpus-page-prev")).toBeDisabled();
    expect(screen.getByTestId("corpus-page-next")).not.toBeDisabled();

    // Next button advances to page 2.
    fireEvent.click(screen.getByTestId("corpus-page-next"));
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 2 of 3",
    );
    expect(screen.getByTestId("corpus-episode-image")).toHaveAttribute(
      "src",
      pages[1].url,
    );

    // Page pill 3 jumps directly to page 3 and disables Next.
    fireEvent.click(screen.getByTestId("corpus-page-pill-3"));
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 3 of 3",
    );
    expect(screen.getByTestId("corpus-episode-image")).toHaveAttribute(
      "src",
      pages[2].url,
    );
    expect(screen.getByTestId("corpus-page-next")).toBeDisabled();

    // Open Zoom modal — starts synchronized on page 3, supports dialog ArrowLeft/ArrowRight
    // while ignoring modifier keys (P2-6) and using aria-live="polite" + aria-current="step".
    expect(screen.getByTestId("corpus-page-indicator")).toHaveAttribute(
      "aria-live",
      "polite",
    );
    expect(screen.getByTestId("corpus-page-pill-3")).toHaveAttribute(
      "aria-current",
      "step",
    );

    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    const modal = screen.getByTestId("corpus-zoom-modal");
    expect(modal).toBeInTheDocument();
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveTextContent(
      "Page 3 of 3",
    );
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveAttribute(
      "aria-live",
      "polite",
    );
    expect(screen.getByTestId("corpus-zoom-image")).toHaveAttribute(
      "src",
      pages[2].url,
    );

    // Modifier combos like Alt+ArrowLeft or Meta+ArrowLeft must NOT hijack browser navigation.
    fireEvent.keyDown(modal, { key: "ArrowLeft", altKey: true });
    fireEvent.keyDown(modal, { key: "ArrowLeft", metaKey: true });
    fireEvent.keyDown(modal, { key: "ArrowLeft", ctrlKey: true });
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveTextContent(
      "Page 3 of 3",
    );

    fireEvent.keyDown(modal, { key: "ArrowLeft" });
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveTextContent(
      "Page 2 of 3",
    );
    expect(screen.getByTestId("corpus-zoom-image")).toHaveAttribute(
      "src",
      pages[1].url,
    );

    // P2-1: Rotating presigned query parameters on live refetch must NOT reset pageIndex or close zoom!
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: `${pages[0].url}?X-Amz-Signature=rotated-sig-2`,
          caption: "Multi-page invoice",
          media_pages: pages.map((p) => ({
            ...p,
            url: `${p.url}?X-Amz-Signature=rotated-sig-2`,
          })),
        }}
      />,
    );
    expect(screen.getByTestId("corpus-zoom-modal")).toBeInTheDocument();
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveTextContent(
      "Page 2 of 3",
    );

    fireEvent.keyDown(screen.getByTestId("corpus-zoom-modal"), {
      key: "ArrowRight",
    });
    expect(screen.getByTestId("corpus-zoom-page-indicator")).toHaveTextContent(
      "Page 3 of 3",
    );

    // Navigate back to page 2 via zoom button and close modal — inline viewer stays on page 2.
    fireEvent.click(screen.getByTestId("corpus-zoom-prev"));
    fireEvent.click(screen.getByRole("button", { name: "Close zoom viewer" }));
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 2 of 3",
    );

    // P2-2: Sparse page numbers (e.g. pages 1 and 3 when page 2 is missing) display real page_number.
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: "https://cdn.futureagi.com/sparse/p1.png",
          caption: "Sparse doc",
          media_pages: [
            {
              page_number: 1,
              url: "https://cdn.futureagi.com/sparse/p1.png",
              kind: "image",
            },
            {
              page_number: 3,
              url: "https://cdn.futureagi.com/sparse/p3.png",
              kind: "image",
            },
          ],
        }}
      />,
    );
    expect(screen.getByTestId("corpus-page-pill-1")).toHaveTextContent("1");
    expect(screen.getByTestId("corpus-page-pill-3")).toHaveTextContent("3");
    fireEvent.click(screen.getByTestId("corpus-page-pill-3"));
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 3 (2 of 2)",
    );

    // Switching to a different 2-page Replay row resets index back to Page 1 of 2.
    const nextRowPages = [
      {
        page_number: 1,
        url: "https://cdn.futureagi.com/other/p1.png",
        mime: "image/png",
        kind: "image",
      },
      {
        page_number: 2,
        url: "https://cdn.futureagi.com/other/p2.png",
        mime: "image/png",
        kind: "image",
      },
    ];
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: nextRowPages[0].url,
          caption: "Second document",
          media_pages: nextRowPages,
        }}
      />,
    );
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent(
      "Page 1 of 2",
    );
    expect(screen.getByTestId("corpus-episode-image")).toHaveAttribute(
      "src",
      nextRowPages[0].url,
    );

    // Compact mode renders "2 pages" badge + "1/2" switcher and flips pages inline.
    rerender(
      <CorpusEpisodeMedia
        compact
        corpusEpisode={{
          media_kind: "image",
          media_url: nextRowPages[0].url,
          caption: "Second document",
          media_pages: nextRowPages,
        }}
      />,
    );
    expect(screen.getByTestId("corpus-page-count-badge")).toHaveTextContent(
      "2 pages",
    );
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent("1/2");
    fireEvent.click(screen.getByTestId("corpus-page-next"));
    expect(screen.getByTestId("corpus-page-indicator")).toHaveTextContent("2/2");

    // Unsafe URLs are filtered out; if only 1 safe page remains, renders standard single-page view.
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: "https://cdn.futureagi.com/safe/only.png",
          media_pages: [
            {
              page_number: 1,
              url: "https://cdn.futureagi.com/safe/only.png",
              kind: "image",
            },
            {
              page_number: 2,
              url: `${"javascript"}:alert(1)`,
              kind: "image",
            },
            {
              page_number: 3,
              url: "/\t/evil.com/p3.png",
              kind: "image",
            },
          ],
        }}
      />,
    );
    expect(screen.queryByTestId("corpus-page-pills")).toBeNull();
    expect(screen.queryByTestId("corpus-page-prev")).toBeNull();
    expect(screen.getByTestId("corpus-episode-image")).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/safe/only.png",
    );
  });

  it("renders Download PDF link when a safe pdf_url is present and hides it for missing or unsafe URLs", () => {
    const pages = [
      {
        page_number: 1,
        url: "https://cdn.futureagi.com/doc/p1.png",
        mime: "image/png",
        kind: "image",
      },
      {
        page_number: 2,
        url: "https://cdn.futureagi.com/doc/p2.png",
        mime: "image/png",
        kind: "image",
      },
    ];
    const pdfUrl = "https://cdn.futureagi.com/doc/document.pdf?sig=abc";

    const { rerender } = render(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: pages[0].url,
          media_pages: pages,
          pdf_url: pdfUrl,
          caption: "SAP 3-page ledger",
        }}
      />,
    );

    const downloadLink = screen.getByTestId("corpus-download-pdf");
    expect(downloadLink).toHaveAttribute("href", pdfUrl);
    expect(downloadLink).toHaveAttribute("target", "_blank");
    expect(downloadLink).toHaveAttribute("rel", "noopener noreferrer");
    expect(downloadLink).toHaveAttribute("download");
    expect(downloadLink).toHaveTextContent("Download PDF");

    // Zoom modal also exposes Download PDF
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(screen.getByTestId("corpus-zoom-download-pdf")).toHaveAttribute(
      "href",
      pdfUrl,
    );

    // Single-page document also renders Download PDF when safe pdf_url is present
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: pages[0].url,
          pdf_url: pdfUrl,
        }}
      />,
    );
    expect(screen.getByTestId("corpus-download-pdf")).toHaveAttribute(
      "href",
      pdfUrl,
    );

    // Unsafe javascript: or data: pdf_url is never rendered
    rerender(
      <CorpusEpisodeMedia
        corpusEpisode={{
          media_kind: "image",
          media_url: pages[0].url,
          media_pages: pages,
          pdf_url: `${"javascript"}:alert(1)`,
        }}
      />,
    );
    expect(screen.queryByTestId("corpus-download-pdf")).toBeNull();
  });
});
