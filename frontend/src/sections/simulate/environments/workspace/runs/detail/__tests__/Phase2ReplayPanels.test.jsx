import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import AestheticVerdictPanel from "../AestheticVerdictPanel";
import DocumentGradePanel from "../DocumentGradePanel";
import GeoReplayPanel from "../GeoReplayPanel";
import ProofTracePanel from "../ProofTracePanel";

describe("Phase 2 guarded visual replay panels", () => {
  describe("graceful null rendering when absent", () => {
    it("all 4 panels render null when their payload is null or undefined", () => {
      expect(
        render(<DocumentGradePanel documentGrade={null} />).container.firstChild,
      ).toBeNull();
      expect(
        render(<GeoReplayPanel geoReplay={null} />).container.firstChild,
      ).toBeNull();
      expect(
        render(<ProofTracePanel proofTrace={null} />).container.firstChild,
      ).toBeNull();
      expect(
        render(<AestheticVerdictPanel aestheticVerdict={null} />).container.firstChild,
      ).toBeNull();
    });
  });

  describe("DocumentGradePanel", () => {
    it("renders editor badge, reward term breakdown, and per-element match rows", () => {
      render(
        <DocumentGradePanel
          documentGrade={{
            editor: "inkscape",
            total: 0.872,
            structure: 0.91,
            visual: 0.84,
            order: 1.0,
            background: 0.95,
            gate: 1.0,
            reward_version: "v3",
            elements: [
              {
                gt_id: "gt-title",
                matched_id: "el-1",
                score: 0.94,
                content: 1.0,
                geometry: 0.92,
                style: 0.88,
                note: "exact text match",
              },
              {
                gt_id: "gt-logo",
                matched_id: null,
                score: 0.0,
                content: 0.0,
                geometry: 0.0,
                style: null,
                note: "missing element",
              },
            ],
          }}
        />,
      );

      expect(screen.getByTestId("document-grade-panel")).toBeTruthy();
      expect(screen.getByTestId("document-grade-editor").textContent).toContain(
        "Inkscape",
      );
      expect(screen.getByTestId("document-grade-version").textContent).toContain(
        "v3",
      );
      expect(screen.getByTestId("document-grade-terms").textContent).toContain(
        "Structure: 0.910",
      );
      expect(screen.getByTestId("document-grade-terms").textContent).toContain(
        "Gate: 1.000",
      );
      expect(screen.getByText("gt-title")).toBeTruthy();
      expect(screen.getByText("el-1")).toBeTruthy();
      expect(screen.getByText("unmatched")).toBeTruthy();
    });
  });

  describe("GeoReplayPanel", () => {
    it("renders minimap, pins, terminal truth marker, cost ledger, and mandatory Mapillary attribution", () => {
      render(
        <GeoReplayPanel
          geoReplay={{
            minimap: { url: "https://cdn.example.com/minimap.png" },
            pins: [{ lat: 41.3851, lon: 2.1734, label: "Port" }],
            guess: { lat: 41.39, lon: 2.17, country: "Spain" },
            truth: {
              lat: 41.3851,
              lon: 2.1734,
              country: "Spain",
              subregion: "Southern Europe",
            },
            distance_km: 0.62,
            country_hit: true,
            region_hit: true,
            cost_ledger: { n_looks: 2, n_maps: 1, n_pins: 1, n_moves: 0 },
            attribution: {
              licence: "CC-BY-SA-4.0",
              source: "Mapillary",
              credit_line: "Imagery © mapper42 / Mapillary (CC BY-SA 4.0)",
            },
          }}
        />,
      );

      expect(screen.getByTestId("geo-replay-panel")).toBeTruthy();
      expect(screen.getByTestId("geo-distance-chip").textContent).toContain(
        "0.62 km",
      );
      expect(screen.getByTestId("geo-country-chip").textContent).toBe(
        "Country hit",
      );
      expect(screen.getByTestId("geo-region-chip").textContent).toBe(
        "Region hit",
      );
      expect(screen.getByTestId("geo-truth-marker")).toBeTruthy();
      expect(screen.getByTestId("geo-cost-ledger").textContent).toContain(
        "n_looks: 2",
      );
      expect(screen.getByTestId("geo-attribution").textContent).toContain(
        "CC BY-SA 4.0",
      );
      const img = screen.getByTestId("geo-minimap").querySelector("img");
      expect(img?.getAttribute("src")).toBe("https://cdn.example.com/minimap.png");
    });

    it("rejects unsafe javascript: minimap URL and omits truth marker when absent", () => {
      render(
        <GeoReplayPanel
          geoReplay={{
            minimap: { url: "javascript:alert(1)" },
            guess: { lat: 48.8566, lon: 2.3522 },
            truth: null,
            distance_km: 12.5,
          }}
        />,
      );

      expect(screen.queryByTestId("geo-minimap")).toBeNull();
      expect(screen.queryByTestId("geo-truth-marker")).toBeNull();
      expect(screen.getByTestId("geo-attribution").textContent).toContain(
        "Mapillary",
      );
    });
  });

  describe("ProofTracePanel", () => {
    it("renders Comparator verdict, axioms, kernel result, and never renders reference_proof", () => {
      const { container } = render(
        <ProofTracePanel
          proofTrace={{
            verdict_line: "Your solution is okay!",
            permitted_axioms_ok: true,
            permitted_axioms: ["Classical.choice", "Quot.sound", "propext"],
            kernel_result: "passed",
            sorry_or_axiom_outcome: "clean",
            reference_proof: "SECRET_GOLD_PROOF_NEVER_SHOW",
            gold_proof: "SECRET_GOLD_PROOF_2",
          }}
        />,
      );

      expect(screen.getByTestId("proof-trace-panel")).toBeTruthy();
      expect(screen.getByTestId("proof-verdict-line").textContent).toContain(
        "Your solution is okay!",
      );
      expect(screen.getByTestId("proof-axioms-chip").textContent).toBe(
        "Permitted axioms OK",
      );
      expect(screen.getByTestId("proof-kernel-chip").textContent).toContain(
        "passed",
      );
      expect(screen.getByTestId("proof-sorry-chip").textContent).toContain(
        "clean",
      );
      expect(container.textContent).not.toContain("SECRET_GOLD_PROOF");
    });
  });

  describe("AestheticVerdictPanel", () => {
    it("renders safe artwork, SHA-256, violations, paint fraction, and judge provenance", () => {
      render(
        <AestheticVerdictPanel
          aestheticVerdict={{
            render_url: "https://cdn.example.com/watercolour.png",
            render_sha256: "a".repeat(64),
            admissible: false,
            violations: ["text_label", "bare_primitives"],
            paint_fraction: 0.042,
            judge_id: "rubric_mock_v1",
            judged: false,
            quality_scored: false,
          }}
        />,
      );

      expect(screen.getByTestId("aesthetic-verdict-panel")).toBeTruthy();
      expect(screen.getByTestId("aesthetic-admissible-chip").textContent).toBe(
        "Rejected by gate",
      );
      expect(screen.getByTestId("aesthetic-violations").textContent).toContain(
        "text_label, bare_primitives",
      );
      expect(screen.getByTestId("aesthetic-paint-chip").textContent).toContain(
        "4.20%",
      );
      expect(screen.getByTestId("aesthetic-judge-chip").textContent).toContain(
        "rubric_mock_v1",
      );
      expect(screen.getByTestId("aesthetic-quality-chip").textContent).toBe(
        "Quality unmeasured",
      );
      expect(screen.getByTestId("aesthetic-render-sha").textContent).toContain(
        "a".repeat(64),
      );
      const img = screen.getByTestId("aesthetic-render").querySelector("img");
      expect(img?.getAttribute("src")).toBe(
        "https://cdn.example.com/watercolour.png",
      );
    });

    it("rejects unsafe javascript: render_url", () => {
      render(
        <AestheticVerdictPanel
          aestheticVerdict={{
            render_url: "javascript:alert(1)",
            admissible: true,
            violations: [],
            paint_fraction: 0.15,
            judge_id: "http_vlm_v1",
            judged: true,
            quality_scored: true,
          }}
        />,
      );

      expect(screen.queryByTestId("aesthetic-render")).toBeNull();
      expect(screen.getByTestId("aesthetic-admissible-chip").textContent).toBe(
        "Admissible",
      );
    });
  });
});
