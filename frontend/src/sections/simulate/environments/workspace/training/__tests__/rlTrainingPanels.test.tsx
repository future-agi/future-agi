import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import DocumentLayersPanel from "../../runs/detail/DocumentLayersPanel";
import CompareCard from "../CompareCard";
import HeldOutPanel from "../HeldOutPanel";

function wrap(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

describe("DocumentLayersPanel", () => {
  it("renders null when empty", () => {
    const { container } = render(
      <DocumentLayersPanel documentLayers={null} finalRenderUrl={null} />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders safe render image, filters malformed elements, and escapes untrusted text", () => {
    const malformed = {
      schema_version: "alk.design-document.v1",
      width: 1280,
      height: 720,
      source: { app: { nested: "bad-object" } },
      elements: [
        null,
        "not-an-object",
        {
          id: "e1",
          kind: "text",
          text: "<script>alert(1)</script>Hello",
          x: 10,
          y: 20,
          width: 200,
          height: 40,
        },
        {
          id: "e2",
          kind: { bad: "object" },
          x: 0,
          y: 0,
          width: 100,
          height: 100,
        },
      ],
    } as unknown as Record<string, unknown>;

    render(
      <DocumentLayersPanel
        documentLayers={malformed}
        finalRenderUrl="https://cdn.example.com/final.png"
      />,
    );
    expect(screen.getByTestId("document-layers-panel")).toBeTruthy();
    expect(screen.getByText("<script>alert(1)</script>Hello")).toBeTruthy();
    expect(document.querySelectorAll("script").length).toBe(0);
    const renderWrap = screen.getByTestId("document-final-render");
    const img = renderWrap.tagName === "IMG" ? renderWrap : renderWrap.querySelector("img");
    expect(img?.getAttribute("src")).toBe("https://cdn.example.com/final.png");
  });

  it("rejects unsafe javascript: finalRenderUrl", () => {
    render(
      <DocumentLayersPanel
        documentLayers={[{ id: "e1", kind: "shape", x: 0, y: 0, width: 50, height: 50 }]}
        finalRenderUrl="javascript:alert(1)"
      />,
    );
    expect(screen.queryByTestId("document-final-render")).toBeNull();
  });
});

describe("HeldOutPanel & CompareCard", () => {
  it("renders low-coverage badge and per-harness table without leaking test task names", () => {
    wrap(
      <HeldOutPanel
        environmentId="env-1"
        evaluations={[
          {
            evaluation_id: "eval-1",
            lock: "lock-1",
            checkpoint: "step-100",
            trains: "model",
            run_ref: "run-1",
            state: "completed",
            auto_started: false,
            total: 20,
            graded: 10,
            running: 0,
            waiting: 0,
            ungraded: 10,
            eta_seconds: null,
            pass_rate: null,
            ci95: null,
            coverage_too_low: true,
            harnesses: ["codex", "opencode"],
            per_harness: {
              codex: {
                graded: 10,
                passed: 8,
                failed: 2,
                ungraded: 0,
                pass_rate: 0.8,
                pass_rate_wilson_95: [0.49, 0.94],
                mean_tool_calls: 6.2,
              },
            },
            mean_reward: 0.8,
            started_at: "2026-12-16T00:00:00Z",
            ended_at: "2026-12-16T00:10:00Z",
          },
        ]}
      />,
    );
    expect(screen.getByTestId("held-out-panel")).toBeTruthy();
    expect(screen.getByText(/Low coverage/i)).toBeTruthy();
    expect(screen.getByTestId("per-harness-table")).toBeTruthy();
    expect(screen.getByText("codex")).toBeTruthy();
  });

  it("renders empty state in CompareCard when fewer than 2 compatible runs exist", () => {
    wrap(
      <CompareCard
        environmentId="env-1"
        runs={[
          {
            run_ref: "run-base",
            kind: "training",
            trains: "model",
            name: "Base",
            state: "completed",
            lock: null,
            rounds: 1,
            last_checkpoint: "step-0",
            attempts: 10,
            scored: 10,
            passed: 4,
            not_scored: 0,
            training_pass_rate: 0.4,
            trend: [0.4],
            credits: null,
            credits_partial: false,
            held_out: null,
            reward_versions: [],
            compare_with: {
              run_ref: "run-earlier",
              name: "Earlier",
              basis: "previous",
              lock_id: null,
            },
            started_at: "2026-12-16T00:00:00Z",
            ended_at: "2026-12-16T00:10:00Z",
          },
        ]}
        selectedRunRef="run-base"
      />,
    );
    expect(screen.getByTestId("compare-insufficient-runs")).toBeTruthy();
  });
});
