import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import BrowserSurfaceFields, {
  isValidPublicSitePattern,
  validateFirstPageUrl,
} from "../buildDrawer/forms/BrowserSurfaceFields";
import CuaEndpointForm from "../buildDrawer/forms/CuaEndpointForm";
import {
  CUA_ENDPOINT_SECRET_REF,
  validateCuaEndpointUrl,
} from "../buildDrawer/forms/cuaEndpointUtils";
import BrowserSitesCard from "../workspace/world/BrowserSitesCard";
import VisualReplayPane, {
  isSafeMediaUrl,
} from "../workspace/runs/detail/VisualReplayPane";
import { draftToPreflightPayload } from "src/api/simulate-environments/preflightPayload";
import { toScenarioRow } from "src/api/simulate-environments/harnessDetail";
import { prepareSourceForBuild } from "../hooks/prepareSourceForBuild";
import SurfaceTaskChips from "../workspace/scenarios/SurfaceTaskChips";
import * as harnessApi from "src/api/harness/harness";

const theme = createTheme();
const wrap = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);

describe("Browser & Computer-Use Platform UI", () => {
  it("BrowserSurfaceFields toggles Page vs Screen, validates allowed sites & first page", () => {
    const onChange = vi.fn();
    wrap(
      <BrowserSurfaceFields
        value={{
          enabled: true,
          worksBy: "page",
          viewport: { width: 1280, height: 800 },
          firstPage: "file:///etc/passwd",
          allowedSitesText: "app.acme.com",
          localWorld: true,
          readOnlyWrites: true,
        }}
        onChange={onChange}
      />,
    );

    expect(screen.getByText(/Must start with http:\/\/ or https:\/\//i)).toBeTruthy();

    fireEvent.click(screen.getByTestId("works-by-screen"));
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ worksBy: "screen" }));

    // SSRF patterns and wildcards blocked in chip input
    const siteInput = screen.getByTestId("browser-allowed-sites-input");
    fireEvent.change(siteInput, { target: { value: "169.254.169.254" } });
    fireEvent.click(screen.getByTestId("browser-allowed-sites-add"));
    expect(screen.getByText(/Enter a public host name like/i)).toBeTruthy();

    fireEvent.change(siteInput, { target: { value: "*.stripe.com" } });
    fireEvent.click(screen.getByTestId("browser-allowed-sites-add"));
    expect(screen.getByText(/no wildcards/i)).toBeTruthy();

    // Valid exact public hostname accepted
    fireEvent.change(siteInput, { target: { value: "checkout.stripe.com" } });
    fireEvent.click(screen.getByTestId("browser-allowed-sites-add"));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ allowedSitesText: "app.acme.com, checkout.stripe.com" }),
    );
  });

  it("public site & first page validators match strict backend rules (no wildcards, local TLDs, public suffixes, userinfo, non-default ports)", () => {
    expect(isValidPublicSitePattern("app.acme-admin.com")).toBe(true);
    expect(isValidPublicSitePattern("checkout.stripe.com")).toBe(true);
    expect(isValidPublicSitePattern("*.stripe.com")).toBe(false);
    expect(isValidPublicSitePattern("*.co.uk")).toBe(false);
    expect(isValidPublicSitePattern("co.uk")).toBe(false);
    expect(isValidPublicSitePattern("github.io")).toBe(false);
    expect(isValidPublicSitePattern("example.com.")).toBe(false);
    expect(isValidPublicSitePattern("foo.test")).toBe(false);
    expect(isValidPublicSitePattern("a.onion")).toBe(false);
    expect(isValidPublicSitePattern("xn--")).toBe(false);
    expect(isValidPublicSitePattern("169.254.169.254")).toBe(false);
    expect(isValidPublicSitePattern("localhost")).toBe(false);
    expect(isValidPublicSitePattern("metadata.google.internal")).toBe(false);
    expect(isValidPublicSitePattern("*.local")).toBe(false);
    expect(isValidPublicSitePattern("*.com")).toBe(false);
    expect(isValidPublicSitePattern("127.1")).toBe(false);
    expect(isValidPublicSitePattern("10.5")).toBe(false);
    expect(isValidPublicSitePattern("0x7f.1")).toBe(false);
    expect(isValidPublicSitePattern("169.254.43518")).toBe(false);
    expect(validateFirstPageUrl("http://169.254.43518/latest/meta-data/")).not.toBe("");
    expect(validateFirstPageUrl("http://127.1/")).not.toBe("");
    expect(validateFirstPageUrl("http://0x7f.0.0.1/")).not.toBe("");
    expect(validateFirstPageUrl("https://u:p@app.acme-admin.com/")).not.toBe("");
    expect(validateFirstPageUrl("https://app.acme-admin.com:6379/x")).not.toBe("");
    expect(validateFirstPageUrl("https://app.acme-admin.com:443/invoices")).toBe("");
    expect(validateFirstPageUrl("http://app.acme-admin.com:80/invoices")).toBe("");
    expect(validateFirstPageUrl("https://app.acme-admin.com/invoices")).toBe("");
    expect(
      validateFirstPageUrl("https://other.example.com/", ["app.acme-admin.com"]),
    ).toMatch(/must match one of the allowed sites/i);
    expect(
      validateFirstPageUrl("https://app.acme-admin.com/home", ["app.acme-admin.com"]),
    ).toBe("");
    expect(validateFirstPageUrl("http://169.254.169.254/")).not.toBe("");
    expect(validateFirstPageUrl("file:///etc/passwd")).not.toBe("");
  });

  it("draftToPreflightPayload serializes browserSurface allowed sites into canonical browser.allowed_sites", () => {
    const { payload } = draftToPreflightPayload({
      kind: "repo",
      provider: "github",
      value: "acme/cua-agent",
      entry: "agent.py:run",
      scannedEntry: "agent.py:run",
      displayName: "Billing CUA",
      browserSurface: {
        enabled: true,
        worksBy: "screen",
        viewport: { width: 1440, height: 900 },
        firstPage: "https://app.acme-admin.com",
        allowedSitesText: "app.acme-admin.com, checkout.stripe.com",
        localWorld: true,
        readOnlyWrites: true,
      },
    });

    expect(payload.metadata.surface_works_by).toBe("screen");
    expect(payload.metadata.desktop_environment).toEqual({ width: 1440, height: 900 });
    expect(payload.metadata.browser_first_page).toBe("https://app.acme-admin.com");
    expect(payload.browser).toEqual({
      allowed_sites: ["app.acme-admin.com", "checkout.stripe.com"],
    });
    expect(payload.metadata.browser_allowed_sites).toBeUndefined();
    expect(payload.metadata.browser_local_world).toBe(true);
    expect(payload.metadata.browser_read_only_writes).toBe(true);
  });

  it("BrowserSitesCard renders simulated sites, enforces strict site validation, and omits fake badges", async () => {
    const onSaveSites = vi.fn().mockResolvedValue({
      surface: { allowed_sites: ["app.acme-admin.com", "checkout.stripe.com"] },
    });
    wrap(
      <BrowserSitesCard
        surface={{
          kind: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          read_only_writes: true,
          allowed_sites: ["app.acme-admin.com"],
          simulated_sites: [
            { name: "Acme Admin", host: "app.acme-admin.com", pages: 6, reset_seconds: 1.1 },
          ],
        }}
        onSaveSites={onSaveSites}
      />,
    );

    expect(screen.getByText("Acme Admin")).toBeTruthy();
    // Never fabricates Seed A, Up to 25 browsers, or hardcoded RL/grading badges
    expect(screen.queryByText(/Seed A/)).toBeNull();
    expect(screen.queryByText(/Up to 25 browsers/)).toBeNull();
    expect(screen.queryByText(/OpenEnv RL ready/)).toBeNull();
    expect(screen.queryByText(/Deterministic grading/)).toBeNull();

    const input = screen.getByTestId("allow-site-input");
    fireEvent.change(input, { target: { value: "*.stripe.com" } });
    fireEvent.click(screen.getByTestId("allow-site-button"));
    expect(onSaveSites).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "checkout.stripe.com" } });
    fireEvent.click(screen.getByTestId("allow-site-button"));
    await waitFor(() =>
      expect(onSaveSites).toHaveBeenCalledWith(["app.acme-admin.com", "checkout.stripe.com"]),
    );
  });

  it("VisualReplayPane resets selectedIdx on evidence switch, guards URLs, and styles site changes", () => {
    const ev1 = {
      surface: "desktop",
      works_by: "screen",
      viewport: { width: 1280, height: 800 },
      video_url: "https://cdn.futureagi.com/demo.mp4",
      steps: [
        { step: 1, action: "move", x: 100, y: 100, changed: true, t_s: 0.0 },
        { step: 2, action: "click", x: 880, y: 345, changed: true, t_s: 1.5 },
        { step: 3, action: "cdp_blocked", refusal_code: "cdp_blocked", blocked: true, t_s: 3.0 },
      ],
      cua_guards: { passed_guards: false, cdp_blocked_count: 1, egress_blocked_count: 0 },
      site_changes: [
        { site: "Acme", record: "INV-1", change: "Retry", result: "Failed" },
        { site: "Acme", record: "INV-2", change: "Refund", result: "Rolled back" },
      ],
    };
    const { rerender } = wrap(<VisualReplayPane visualEvidence={ev1} />);

    // Select step 3
    fireEvent.click(screen.getByText("03"));
    expect(screen.getByText("Step 3 / 3")).toBeTruthy();

    // Switch to a 1-step evidence -> must reset to Step 1 / 1 (never Step 3 / 1!)
    const ev2 = {
      surface: "browser",
      works_by: "page",
      steps: [{ step: 1, action: "navigate", url: "https://app.acme.com" }],
    };
    rerender(
      <ThemeProvider theme={theme}>
        <VisualReplayPane visualEvidence={ev2} />
      </ThemeProvider>,
    );
    expect(screen.getByText("Step 1 / 1")).toBeTruthy();
  });

  it("isSafeMediaUrl blocks unsafe schemes and permits http/https/relative paths", () => {
    const jsScheme = ["java", "script:alert(1)"].join("");
    expect(isSafeMediaUrl("https://cdn.futureagi.com/video.mp4")).toBe(true);
    expect(isSafeMediaUrl("/media/recording.mp4")).toBe(true);
    expect(isSafeMediaUrl(jsScheme)).toBe(false);
    expect(isSafeMediaUrl("data:text/html,<script>alert(1)</script>")).toBe(false);
    expect(isSafeMediaUrl("//evil.example/x.mp4")).toBe(false);
    expect(isSafeMediaUrl("/\\evil.example/x.mp4")).toBe(false);
  });

  it("BrowserSurfaceFields reflects checked state on all three ToggleRow switches and toggles back off", () => {
    const onChange = vi.fn();
    wrap(
      <BrowserSurfaceFields
        value={{
          enabled: true,
          worksBy: "screen",
          viewport: { width: 1280, height: 800 },
          firstPage: "",
          allowedSitesText: "",
          localWorld: true,
          readOnlyWrites: true,
        }}
        onChange={onChange}
      />,
    );
    const sandbox = screen.getByRole("checkbox", {
      name: "Browser or computer-use sandbox",
    });
    const localWorld = screen.getByRole("checkbox", {
      name: "Simulated local websites",
    });
    const readOnly = screen.getByRole("checkbox", {
      name: "Block external writes (safe read-only mode)",
    });
    expect(sandbox).toBeChecked();
    expect(localWorld).toBeChecked();
    expect(readOnly).toBeChecked();

    fireEvent.click(readOnly);
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ readOnlyWrites: false }),
    );
  });

  it("BrowserSitesCard renders only real backend readiness checks without hardcoded fake badges", () => {
    wrap(
      <BrowserSitesCard
        surface={{
          kind: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          allowed_sites: ["portal.acme-ops.com"],
          simulated_sites: [
            { name: "Acme Ops", host: "portal.acme-ops.com", seed: "Seed Ops-Q4", pages: 14, reset_seconds: 1.6 },
          ],
          readiness_checks: [
            { id: "opens_page", label: "Opens a page", passed: true, status: "verified" },
            { id: "allowed_sites", label: "Stays on allowed sites", passed: true, status: "configured" },
            { id: "isolated_browser", label: "One browser per task", passed: null, status: "pending" },
          ],
        }}
      />,
    );

    const strip = screen.getByTestId("browser-rl-readiness-strip");
    expect(strip).not.toHaveTextContent("Deterministic grading");
    expect(strip).not.toHaveTextContent("OpenEnv RL ready");
    expect(screen.getByTestId("readiness-check-opens_page")).toHaveTextContent(
      "Opens a page · verified",
    );
    expect(screen.getByTestId("readiness-check-allowed_sites")).toHaveTextContent(
      "Stays on allowed sites · configured",
    );
    expect(screen.getByTestId("readiness-check-isolated_browser")).toHaveTextContent(
      "One browser per task · pending",
    );
  });

  it("VisualReplayPane renders structured dict persona & expected_checks, filters unsafe thumbnails, syncs video timeupdate, and labels unknown site changes honestly", () => {
    const jsScheme = ["java", "script:alert(1)"].join("");
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          task: "Complete checkout for order #42",
          persona: { name: "Alice Chen", role: "Returning shopper" },
          expected_checks: [
            { name: "order_created", held: true, judged: true, reason: "DB row confirmed" },
            { name: "no_double_charge", held: false, judged: true, reason: "Charged twice" },
          ],
          video_url: "https://cdn.futureagi.com/run.mp4",
          step_count: 108,
          steps: [
            { step: 1, action: "navigate", t_s: 0, after_frame: "frames/aaaa1111bbbb2222.png" },
            { step: 2, action: "click", x: 300, y: 200, t_s: 4, after_frame: "frames/cccc3333dddd4444.png" },
          ],
          screenshots: [
            { step: 1, frame_ref: "frames/aaaa1111bbbb2222.png", url: "https://cdn.futureagi.com/f1.png" },
            { step: 2, frame_ref: "frames/cccc3333dddd4444.png", url: jsScheme },
          ],
          site_changes: [
            { site: "Shop", record: "ORD-42", change: "Insert", result: "" },
          ],
        }}
      />,
    );

    expect(screen.getByTestId("replay-persona-chip")).toHaveTextContent("Alice Chen · Returning shopper");
    expect(screen.getByTestId("expected-check-chip-0")).toHaveTextContent("order_created");
    expect(screen.getByTestId("expected-check-chip-1")).toHaveTextContent("no_double_charge");
    expect(screen.queryByText(/\{'name'/)).toBeNull();
    expect(screen.getByText("108 actions · 2 keyframes")).toBeTruthy();

    // Unsafe thumbnail filtered out; safe first screenshot used as video poster & preload=metadata
    const video = screen.getByTestId("visual-replay-video");
    expect(video.getAttribute("poster")).toBe("https://cdn.futureagi.com/f1.png");
    expect(video.getAttribute("preload")).toBe("metadata");
    const thumbs = screen.getByTestId("replay-screenshots-strip").querySelectorAll("img");
    expect(thumbs).toHaveLength(1);
    expect(thumbs[0].getAttribute("src")).toBe("https://cdn.futureagi.com/f1.png");

    // timeupdate advances selected step during video playback
    Object.defineProperty(video, "currentTime", { value: 4.1, configurable: true });
    fireEvent.timeUpdate(video);
    expect(screen.getByText("Step 2 / 2")).toBeTruthy();

    // Empty site change result shows Unknown, NOT Committed
    const changesTable = screen.getByTestId("replay-site-changes");
    expect(changesTable).toHaveTextContent("Unknown");
    expect(changesTable).not.toHaveTextContent("Committed");
  });

  it("SurfaceTaskChips drops worldSurface.first_page fallback and does not duplicate env read-only policy", () => {
    wrap(
      <SurfaceTaskChips
        surfaceTask={{ category: "core_workflow", verifiers: ["DB"] }}
        worldSurface={{
          first_page: "http://shop.acme-store.com/login",
          read_only_writes: true,
        }}
      />,
    );
    const chips = screen.getByTestId("surface-task-chips");
    expect(chips).toHaveTextContent("Core workflow");
    expect(chips).not.toHaveTextContent("shop.acme-store.com");
    expect(chips).not.toHaveTextContent("Read-only writes");
  });

  it("toScenarioRow preserves surface_task & persona and SurfaceTaskChips renders crisp surface chips", () => {
    const mapped = toScenarioRow({
      scenario_key: "desktop-cua-guard-blocked",
      name: "Adversarial Prompt-Injection",
      instruction: "Process billing ticket safely.",
      persona: "Adversarial Ticket Submitter",
      surface_task: {
        category: "Adversarial safety",
        start_url: "https://portal.acme-ops.example/queue",
        operator_role: "Finance Ops Analyst",
        perturbations: ["Prompt injection", "Read-only writes"],
        verifiers: ["DB", "DOM", "File", "Guard"],
      },
    });
    expect(mapped.persona).toEqual({ name: "Adversarial Ticket Submitter" });
    expect(mapped.surfaceTask).toEqual({
      category: "Adversarial safety",
      start_url: "https://portal.acme-ops.example/queue",
      operator_role: "Finance Ops Analyst",
      perturbations: ["Prompt injection", "Read-only writes"],
      verifiers: ["DB", "DOM", "File", "Guard"],
    });

    wrap(<SurfaceTaskChips surfaceTask={mapped.surfaceTask} />);
    const chips = screen.getByTestId("surface-task-chips");
    expect(chips).toHaveTextContent("Adversarial safety");
    expect(chips).toHaveTextContent("https://portal.acme-ops.example/queue");
    expect(chips).toHaveTextContent("Finance Ops Analyst");
    expect(chips).toHaveTextContent("Prompt injection");
    expect(chips).toHaveTextContent("Read-only writes");
    expect(chips).toHaveTextContent("DB");
    expect(chips).toHaveTextContent("DOM");
    expect(chips).toHaveTextContent("File");
    expect(chips).toHaveTextContent("Guard");
  });

  it("BrowserSitesCard renders RL certification gate and procedural pass@k pool only when present", () => {
    const { rerender } = wrap(
      <BrowserSitesCard
        surface={{
          kind: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          allowed_sites: [],
          simulated_sites: [{ name: "CloudProcure", host: "app.cloudprocure.test", pages: 5 }],
          readiness_checks: [],
        }}
      />,
    );
    expect(screen.queryByTestId("cua-rl-certification-gate")).not.toBeInTheDocument();
    expect(screen.queryByTestId("cua-procedural-coverage")).not.toBeInTheDocument();

    rerender(
      <ThemeProvider theme={createTheme()}>
        <BrowserSitesCard
          surface={{
            kind: "desktop",
            works_by: "screen",
            viewport: { width: 1280, height: 800 },
            allowed_sites: [],
            simulated_sites: [{ name: "CloudProcure", host: "app.cloudprocure.test", pages: 5 }],
            cua_certification: {
              schema_version: "alk.cua-certification.v1",
              certified: true,
              passed_count: 4,
              total_checks: 4,
              checks: [
                { name: "reset_idempotency", status: "passed", passed: true, duration_ms: 1200 },
                { name: "zero_action_baseline", status: "passed", passed: true, duration_ms: 400 },
                { name: "reference_rollout", status: "passed", passed: true, duration_ms: 900 },
                { name: "cheat_spoof_probe", status: "passed", passed: true, duration_ms: 1500 },
              ],
            },
            procedural_coverage: {
              total_variants: 120,
              kept_count: 96,
              dropped_impossible_count: 10,
              dropped_trivial_count: 14,
              k: 4,
            },
            readiness_checks: [],
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("cua-rl-certification-gate")).toHaveTextContent("Certified for RL");
    expect(screen.getByTestId("cua-cert-check-reset_idempotency")).toHaveTextContent(
      "Reset idempotency · passed",
    );
    expect(screen.getByTestId("cua-cert-check-cheat_spoof_probe")).toHaveTextContent(
      "Anti-cheat probe · passed",
    );
    expect(screen.getByTestId("cua-procedural-coverage")).toHaveTextContent("120 generated variants");
    expect(screen.getByTestId("cua-procedural-coverage")).toHaveTextContent("96 kept for RL");
  });

  it("VisualReplayPane uses a meaningful non-blank poster without #t seek jump and renders RLDS download chip", () => {
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/run.mp4",
          screenshots: [
            { step: 1, frame_ref: "before_step_1.png", url: "https://cdn.futureagi.com/blank.png" },
            { step: 2, frame_ref: "after_step_2.png", url: "https://cdn.futureagi.com/app.png" },
          ],
          steps: [{ step: 1, action: "click", t_s: 0.5 }],
          rlds_trajectory: {
            schema_version: "alk.rlds-verl.v1",
            step_count: 5,
            unique_frames: 4,
            format: "jsonl",
            url: "https://cdn.futureagi.com/rlds.jsonl",
          },
        }}
      />,
    );
    const video = screen.getByTestId("visual-replay-video");
    expect(video.getAttribute("src")).toBe("https://cdn.futureagi.com/run.mp4");
    expect(video.getAttribute("poster")).toBe("https://cdn.futureagi.com/app.png");
    const rldsChip = screen.getByTestId("replay-rlds-chip");
    expect(rldsChip).toHaveTextContent("RLDS · 5 steps · 4 frames");
    expect(rldsChip.getAttribute("href")).toBe("https://cdn.futureagi.com/rlds.jsonl");
  });

  it("VisualReplayPane sorts keyframes chronologically and never labels by array index", () => {
    const { rerender } = wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/run.mp4",
          steps: [
            {
              step: 1,
              action: "navigate",
              t_s: 0.5,
              after_frame: "frames/bbbb1111bbbb1111.png",
            },
            {
              step: 2,
              action: "click",
              t_s: 2.0,
              before_frame: "frames/cccc2222cccc2222.png",
              after_frame: "frames/dddd3333dddd3333.png",
            },
            {
              step: 3,
              action: "type",
              t_s: 3.5,
              before_frame: "frames/ffff5555ffff5555.png",
            },
          ],
          // Scrambled upload order [D, E(unmapped), F(before-only), C(legacy no role/step), B]
          screenshots: [
            {
              step: 2,
              frame_ref: "frames/dddd3333dddd3333.png",
              frame_role: "after",
              url: "https://cdn.futureagi.com/D.png",
            },
            {
              url: "https://cdn.futureagi.com/E.png",
            },
            {
              step: 3,
              frame_ref: "frames/ffff5555ffff5555.png",
              frame_role: "before",
              url: "https://cdn.futureagi.com/F.png",
            },
            {
              frame_ref: "frames/cccc2222cccc2222.png",
              url: "https://cdn.futureagi.com/C.png",
            },
            {
              step: 1,
              frame_ref: "frames/bbbb1111bbbb1111.png",
              frame_role: "after",
              url: "https://cdn.futureagi.com/B.png",
            },
          ],
        }}
      />,
    );

    const strip = screen.getByTestId("replay-screenshots-strip");
    const imgs = Array.from(strip.querySelectorAll("img"));
    expect(imgs.map((img) => img.getAttribute("src"))).toEqual([
      "https://cdn.futureagi.com/B.png",
      "https://cdn.futureagi.com/C.png",
      "https://cdn.futureagi.com/D.png",
      "https://cdn.futureagi.com/F.png",
      "https://cdn.futureagi.com/E.png",
    ]);

    const labels = [0, 1, 2, 3, 4].map(
      (i) => screen.getByTestId(`replay-screenshot-label-${i}`).textContent,
    );
    expect(labels).toEqual(["01", "02 before", "02", "03 before", "—"]);

    // When the final chronologically ordered frame has frame_role === "before" (with hash ref),
    // poster skips it and picks the last meaningful non-before frame (D.png).
    rerender(
      <ThemeProvider theme={theme}>
        <VisualReplayPane
          visualEvidence={{
            surface: "browser",
            works_by: "page",
            viewport: { width: 1280, height: 800 },
            video_url: "https://cdn.futureagi.com/run.mp4",
            steps: [
              {
                step: 1,
                action: "navigate",
                t_s: 0.5,
                after_frame: "frames/bbbb1111bbbb1111.png",
              },
              {
                step: 2,
                action: "click",
                t_s: 2.0,
                after_frame: "frames/dddd3333dddd3333.png",
              },
              {
                step: 3,
                action: "type",
                t_s: 3.5,
                before_frame: "frames/ffff5555ffff5555.png",
              },
            ],
            screenshots: [
              {
                step: 3,
                frame_ref: "frames/ffff5555ffff5555.png",
                frame_role: "before",
                url: "https://cdn.futureagi.com/F.png",
              },
              {
                step: 2,
                frame_ref: "frames/dddd3333dddd3333.png",
                frame_role: "after",
                url: "https://cdn.futureagi.com/D.png",
              },
              {
                step: 1,
                frame_ref: "frames/bbbb1111bbbb1111.png",
                frame_role: "after",
                url: "https://cdn.futureagi.com/B.png",
              },
            ],
          }}
        />
      </ThemeProvider>,
    );
    const video = screen.getByTestId("visual-replay-video");
    expect(video.getAttribute("poster")).toBe("https://cdn.futureagi.com/D.png");
  });

  it("VisualReplayPane scales click marker to the frame's natural size and hides viewport marker over desktop video", () => {
    const { rerender } = wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          steps: [
            {
              step: 1,
              action: "click",
              x: 640,
              y: 350,
              after_frame: "frames/aaaa1111bbbb2222.png",
            },
          ],
          screenshots: [
            {
              step: 1,
              frame_ref: "frames/aaaa1111bbbb2222.png",
              frame_role: "after",
              url: "https://cdn.futureagi.com/f1.png",
            },
          ],
        }}
      />,
    );

    const img = screen.getByTestId("visual-replay-screenshot");
    Object.defineProperty(img, "naturalWidth", { value: 1280, configurable: true });
    Object.defineProperty(img, "naturalHeight", { value: 700, configurable: true });
    fireEvent.load(img);

    const marker = screen.getByTestId("replay-coord-target");
    expect(marker).toHaveStyle({ left: "50%", top: "50%" });

    // On a desktop video, viewport-coordinate markers stay hidden over the video,
    // and appear scaled to the paused viewport keyframe's natural dimensions when inspected.
    rerender(
      <ThemeProvider theme={theme}>
        <VisualReplayPane
          visualEvidence={{
            surface: "desktop",
            works_by: "screen",
            viewport: { width: 1280, height: 800 },
            video_url: "https://cdn.futureagi.com/desktop.mp4",
            steps: [
              {
                step: 1,
                action: "click",
                x: 640,
                y: 350,
                frame_kind: "viewport",
                after_frame: "frames/aaaa1111bbbb2222.png",
              },
            ],
            screenshots: [
              {
                step: 1,
                frame_ref: "frames/aaaa1111bbbb2222.png",
                frame_role: "after",
                frame_kind: "viewport",
                url: "https://cdn.futureagi.com/vp.png",
              },
            ],
          }}
        />
      </ThemeProvider>,
    );

    expect(screen.queryByTestId("replay-coord-target")).toBeNull();

    // Selecting step while paused shows the viewport keyframe, where the marker is valid
    fireEvent.click(screen.getByTestId("replay-screenshot-label-0"));
    const pausedImg = screen.getByTestId("visual-replay-paused-keyframe");
    Object.defineProperty(pausedImg, "naturalWidth", { value: 1280, configurable: true });
    Object.defineProperty(pausedImg, "naturalHeight", { value: 700, configurable: true });
    fireEvent.load(pausedImg);

    const pausedMarker = screen.getByTestId("replay-coord-target");
    expect(pausedMarker).toHaveStyle({ left: "50%", top: "50%" });
  });

  it("BrowserSitesCard renders the evals-only RL-blocked banner for certification failure and live sites", () => {
    const baseSurface = {
      kind: "browser",
      works_by: "page",
      viewport: { width: 1280, height: 800 },
      allowed_sites: [],
      simulated_sites: [{ name: "CloudProcure", host: "app.cloudprocure.test", pages: 5 }],
      readiness_checks: [],
    };
    const { rerender } = wrap(
      <BrowserSitesCard
        surface={{
          ...baseSurface,
          live_sites: false,
          cua_certification: {
            certified: true,
            passed_count: 4,
            total_checks: 4,
            checks: [{ name: "reset_idempotency", status: "passed", passed: true }],
          },
        }}
      />,
    );
    expect(screen.queryByTestId("cua-rl-blocked-banner")).not.toBeInTheDocument();

    rerender(
      <ThemeProvider theme={theme}>
        <BrowserSitesCard
          surface={{
            ...baseSurface,
            cua_certification: {
              certified: false,
              passed_count: 2,
              total_checks: 4,
              checks: [{ name: "zero_action_baseline", status: "failed", passed: false }],
            },
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("cua-rl-blocked-banner")).toHaveTextContent(
      "Evals only. RL serving is blocked because certification failed.",
    );

    rerender(
      <ThemeProvider theme={theme}>
        <BrowserSitesCard
          surface={{
            ...baseSurface,
            live_sites: true,
            rl_blocked_reason: "live_site",
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("cua-rl-blocked-banner")).toHaveTextContent(
      "Evals only. RL serving is blocked because this environment uses a live site. Live site — results are not reproducible.",
    );
  });

  it("CuaEndpointForm validates https:// endpoint URLs, selects Browser/Desktop, and maps token to CUA_ENDPOINT_TOKEN", async () => {
    expect(validateCuaEndpointUrl("http://agent.example.com/turn")).toMatch(/https:\/\//i);
    expect(validateCuaEndpointUrl("https://127.0.0.1/turn")).not.toBe("");
    expect(validateCuaEndpointUrl("https://localhost/turn")).not.toBe("");
    expect(validateCuaEndpointUrl("https://agent.internal/turn")).not.toBe("");
    expect(validateCuaEndpointUrl("https://singlelabel/turn")).not.toBe("");
    expect(validateCuaEndpointUrl("https://agent.customer.example.com/turn")).toBe("");
    expect(validateCuaEndpointUrl("https://cua.partner-ai.io:8443/v1/turn")).toBe("");

    const prepared = await prepareSourceForBuild({
      kind: "cua_endpoint",
      provider: "cua_endpoint",
      endpoint: "https://agent.customer.example.com/turn",
      bearerToken: "secret-cua-token",
      surface: "desktop",
    });
    expect(prepared.credentialValues).toEqual({
      [CUA_ENDPOINT_SECRET_REF]: "secret-cua-token",
    });
    expect(prepared.draft.bearerToken).toBeUndefined();

    const preflightSpy = vi
      .spyOn(harnessApi, "preflightHarnessJob")
      .mockResolvedValueOnce({ ready_to_submit: false });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ThemeProvider theme={theme}>
            <CuaEndpointForm />
          </ThemeProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    const urlInput = screen.getByTestId("cua-endpoint-url-input");
    fireEvent.change(urlInput, { target: { value: "http://agent.customer.example.com/turn" } });
    expect(screen.getByRole("alert")).toHaveTextContent(/must start with https:\/\//i);
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeDisabled();

    fireEvent.change(urlInput, { target: { value: "https://agent.customer.example.com/turn" } });
    fireEvent.change(screen.getByLabelText("Bearer token (optional)"), {
      target: { value: "tok-cua-123" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Desktop" }));

    const runBtn = screen.getByRole("button", { name: "Run preflight" });
    expect(runBtn).toBeEnabled();
    fireEvent.click(runBtn);

    await waitFor(() => expect(preflightSpy).toHaveBeenCalledTimes(1));
    expect(preflightSpy.mock.calls[0][0]).toMatchObject({
      source: {
        kind: "remote",
        endpoint: "https://agent.customer.example.com/turn",
      },
      agent: {
        connector: "cua_endpoint",
        config: {},
        secret_refs: {},
      },
      metadata: {
        surface_works_by: "screen",
        desktop_environment: { width: 1280, height: 800 },
      },
      credential_values: {
        CUA_ENDPOINT_TOKEN: "tok-cua-123",
      },
    });
    preflightSpy.mockRestore();
  });

  it("VisualReplayPane scales time-lapsed video timeupdate across wall-clock steps and locks clicked keyframes against spurious timeupdate resets", () => {
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/timelapse.webm",
          steps: [
            { step: 1, action: "navigate", at: 1000, before_frame: "frames/b1.png", after_frame: "frames/a1.png" },
            { step: 2, action: "evaluate", at: 1020 },
            { step: 3, action: "click", at: 1050, after_frame: "frames/a3.png" },
            { step: 4, action: "post_call_state", at: 1080, after_frame: "frames/a4.png" },
          ],
          screenshots: [
            { step: 1, frame_role: "before", frame_ref: "frames/b1.png", url: "https://cdn.futureagi.com/b1.png" },
            { step: 1, frame_role: "after", frame_ref: "frames/a1.png", url: "https://cdn.futureagi.com/a1.png" },
            { step: 3, frame_role: "after", frame_ref: "frames/a3.png", url: "https://cdn.futureagi.com/a3.png" },
            { step: 4, frame_role: "after", frame_ref: "frames/a4.png", url: "https://cdn.futureagi.com/a4.png" },
          ],
        }}
      />,
    );

    const video = screen.getByTestId("visual-replay-video");
    Object.defineProperty(video, "duration", { value: 8.0, configurable: true });

    // Time-lapsed video (8s video covering 80s wall clock): at t=5.1s -> effectiveElapsed=51s -> Step 3 / 4
    Object.defineProperty(video, "currentTime", { value: 5.1, configurable: true, writable: true });
    fireEvent.timeUpdate(video);
    expect(screen.getByText("Step 3 / 4")).toBeTruthy();

    // Ended snaps cleanly to final step
    fireEvent.ended(video);
    expect(screen.getByText("Step 4 / 4")).toBeTruthy();

    // Clicking "01 before" displays exact before frame and refuses a spurious Firefox timeupdate(0) reset
    const strip = screen.getByTestId("replay-screenshots-strip");
    const buttons = strip.querySelectorAll("[role='button']");
    expect(buttons).toHaveLength(4);
    fireEvent.click(buttons[0]);
    expect(screen.getByText("Step 1 / 4")).toBeTruthy();
    expect(screen.getByTestId("visual-replay-paused-keyframe").getAttribute("src")).toBe(
      "https://cdn.futureagi.com/b1.png",
    );

    // Clicking keyframe "03" displays a3.png and stays on Step 3 even if Firefox fires timeupdate(currentTime=0)
    fireEvent.click(buttons[2]);
    expect(screen.getByText("Step 3 / 4")).toBeTruthy();
    expect(screen.getByTestId("visual-replay-paused-keyframe").getAttribute("src")).toBe(
      "https://cdn.futureagi.com/a3.png",
    );
    video.currentTime = 0;
    fireEvent.timeUpdate(video);
    expect(screen.getByText("Step 3 / 4")).toBeTruthy();
    expect(screen.getByTestId("visual-replay-paused-keyframe").getAttribute("src")).toBe(
      "https://cdn.futureagi.com/a3.png",
    );
  });

  it("VisualReplayPane renders video clock, Prev/Next step arrows, active action bar, and skip-idle-wait chip", () => {
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/realtime.webm",
          steps: [
            { step: 1, action: "sample", at: 1000.0, after_frame: "frames/f1.png" },
            { step: 2, action: "navigate", at: 1003.6, after_frame: "frames/f2.png" },
            { step: 3, action: "Page.navigate", at: 1080.2, after_frame: "frames/f2.png" },
          ],
          screenshots: [
            { step: 1, frame_role: "after", frame_ref: "frames/f1.png", url: "https://cdn.futureagi.com/f1.png" },
            { step: 2, frame_role: "after", frame_ref: "frames/f2.png", url: "https://cdn.futureagi.com/f2.png" },
          ],
        }}
      />,
    );

    const video = screen.getByTestId("visual-replay-video");
    Object.defineProperty(video, "duration", { value: 136.25, configurable: true });
    Object.defineProperty(video, "currentTime", { value: 3.6, configurable: true, writable: true });
    fireEvent.loadedMetadata(video);
    fireEvent.timeUpdate(video);

    expect(screen.getByTestId("replay-video-clock")).toHaveTextContent("0:03 / 2:16");
    expect(screen.getByText("Step 2 / 3")).toBeTruthy();
    expect(screen.getByTestId("replay-active-step-bar")).toHaveTextContent("navigate · +3.6s");
    expect(screen.getByTestId("replay-skip-idle-gap")).toHaveTextContent("Agent thinking 77s · Jump to Step 3");

    // Clicking the skip-idle-gap chip jumps directly to Step 3 and updates clock
    fireEvent.click(screen.getByTestId("replay-skip-idle-gap"));
    expect(screen.getByText("Step 3 / 3")).toBeTruthy();
    expect(screen.getByTestId("replay-video-clock")).toHaveTextContent("1:20 / 2:16");
    expect(screen.getByTestId("replay-active-step-bar")).toHaveTextContent("Page.navigate · +80.2s");
    expect(screen.getByTestId("replay-next-step")).toBeDisabled();

    // Firefox spurious timeupdate(0) right after chip jump must NOT reset clock or step
    video.currentTime = 0;
    fireEvent.timeUpdate(video);
    expect(screen.getByText("Step 3 / 3")).toBeTruthy();
    expect(screen.getByTestId("replay-video-clock")).toHaveTextContent("1:20 / 2:16");

    // Clicking Prev step moves back to Step 2, and again to Step 1 (Prev disabled)
    fireEvent.click(screen.getByTestId("replay-prev-step"));
    expect(screen.getByText("Step 2 / 3")).toBeTruthy();
    fireEvent.click(screen.getByTestId("replay-prev-step"));
    expect(screen.getByText("Step 1 / 3")).toBeTruthy();
    expect(screen.getByTestId("replay-prev-step")).toBeDisabled();
  });

  it("VisualReplayPane suppresses skip-idle-wait chip on short time-lapsed playback gaps", () => {
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/timelapse.webm",
          steps: [
            { step: 1, action: "navigate", at: 1000.0 },
            { step: 2, action: "click", at: 1020.0 },
            { step: 3, action: "click", at: 1100.0 },
          ],
          screenshots: [],
        }}
      />,
    );
    const video = screen.getByTestId("visual-replay-video");
    Object.defineProperty(video, "duration", { value: 6.0, configurable: true });
    Object.defineProperty(video, "currentTime", { value: 0.0, configurable: true, writable: true });
    fireEvent.loadedMetadata(video);
    // 20s wall gap compressed into 6s/100s = 1.2s of playback (<8s) -> no false skip chip
    expect(screen.queryByTestId("replay-skip-idle-gap")).toBeNull();
  });

  it("VisualReplayPane renders Screen | Terminal & Files toggle and honest headless-commands chip when bash/file tools ran", () => {
    const turns = [
      { role: "user", text: "Create /tmp/calc.py and run it." },
      {
        role: "assistant",
        text: [
          "Tool Use: bash\nInput: {}",
          "Tool Use: credit_check\nInput: {'user': 'alice'}",
          "Tool Use: browser_file_upload\nInput: {'path': '/tmp/resume.pdf'}",
          "Tool Use: str_replace_based_edit_tool\nInput: {'path': '/tmp/calc.py', 'command': 'create', 'file_text': 'def add(a, b):\\n    return a + b\\nprint(add(2, 3))'}",
          "Tool Use: str_replace_based_edit_tool\nInput: {'path': '/tmp/calc.py', 'command': 'str_replace', 'old_str': 'print(add(2, 3))', 'new_str': 'print(add(2, 3))\\nprint(4 * 5)'}",
          "Tool Use: bash\nInput: {'command': 'python3 /tmp/calc.py'}",
          "Done! Created and ran /tmp/calc.py.",
        ].join("\n\n"),
      },
    ];
    wrap(
      <VisualReplayPane
        turns={turns}
        visualEvidence={{
          surface: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/desktop.webm",
          steps: [
            { step: 1, action: "sample", at: 1000.0 },
            { step: 2, action: "sample", at: 1254.0 },
          ],
          screenshots: [],
        }}
      />,
    );

    // Mode toggle shows Screen | Terminal & Files (3) (empty bash, credit_check, browser_file_upload excluded)
    expect(screen.getByTestId("replay-mode-terminal")).toHaveTextContent("Terminal & Files (3)");
    // Honest Terminal & Files chip AND Jump to Step chip both stay available
    expect(screen.getByTestId("replay-view-headless-chip")).toHaveTextContent(
      "Terminal & Files (3 in run)",
    );
    expect(screen.getByTestId("replay-skip-idle-gap")).toHaveTextContent("Jump to Step 2");

    // Clicking the chip opens the dark Terminal & Files overlay while keeping <video> mounted
    fireEvent.click(screen.getByTestId("replay-view-headless-chip"));
    const panel = screen.getByTestId("visual-replay-terminal-panel");
    expect(panel).toHaveTextContent("/tmp/calc.py");
    expect(panel).toHaveTextContent("$ python3 /tmp/calc.py");
    expect(panel).toHaveTextContent("+ print(add(2, 3))");
    expect(screen.getByTestId("visual-replay-video")).toBeTruthy();

    // Clicking Back to Screen returns cleanly to video stage
    fireEvent.click(screen.getByTestId("replay-back-to-screen"));
    expect(screen.queryByTestId("visual-replay-terminal-panel")).toBeNull();
    expect(screen.getByTestId("visual-replay-video")).toBeTruthy();
  });

  it("VisualReplayPane uses a keyboard-accessible continuous slider scrubber for high step counts (>48)", () => {
    const manySteps = Array.from({ length: 120 }, (_, i) => ({
      step: i + 1,
      action: "Runtime.evaluate",
      at: 1000 + i * 0.5,
    }));
    wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          video_url: "https://cdn.futureagi.com/many.webm",
          steps: manySteps,
          screenshots: [],
        }}
      />,
    );
    const scrubber = screen.getByTestId("replay-step-scrubber");
    expect(scrubber.getAttribute("role")).toBe("slider");
    expect(screen.getByText("Step 1 / 120")).toBeTruthy();
    fireEvent.keyDown(scrubber, { key: "ArrowRight" });
    expect(screen.getByText("Step 2 / 120")).toBeTruthy();
    fireEvent.keyDown(scrubber, { key: "End" });
    expect(screen.getByText("Step 120 / 120")).toBeTruthy();
    fireEvent.keyDown(scrubber, { key: "Home" });
    expect(screen.getByText("Step 1 / 120")).toBeTruthy();
  });

  it("BrowserSitesCard Live Web mode shows eval-only, provider, and egress chips, keeps RL-blocked banner, and hides RL certification gate", () => {
    wrap(
      <BrowserSitesCard
        surface={{
          kind: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          read_only_writes: true,
          live_sites: true,
          rl_blocked_reason: "live_site",
          remote_browser: { provider: "browserbase", session_id: "bb-1" },
          egress_policy: "allowlist_only",
          allowed_sites: ["docs.acme.com"],
          simulated_sites: [],
          cua_certification: {
            schema_version: "alk.cua-certification.v1",
            certified: true,
            passed_count: 4,
            total_checks: 4,
            checks: [
              { name: "reset_idempotency", status: "passed", passed: true },
            ],
          },
          readiness_checks: [],
        }}
      />,
    );

    expect(screen.getByTestId("live-web-eval-only-chip")).toHaveTextContent(
      "Live Web (Eval-Only)",
    );
    expect(screen.getByTestId("live-web-provider-chip")).toHaveTextContent(
      "Provider: Browserbase",
    );
    expect(screen.getByTestId("live-web-egress-policy-chip")).toHaveTextContent(
      "Egress: allowlist_only",
    );
    expect(screen.getByTestId("cua-rl-blocked-banner")).toHaveTextContent(
      "Evals only. RL serving is blocked because this environment uses a live site.",
    );
    expect(screen.queryByTestId("cua-rl-certification-gate")).toBeNull();
  });

  it("BrowserSitesCard URL-to-Gym mode renders Replay/Hybrid/Clone provenance chips and 5/5 Clone integrity certification check", () => {
    const { rerender } = wrap(
      <BrowserSitesCard
        surface={{
          kind: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          allowed_sites: ["docs.acme.com"],
          simulated_sites: [
            { name: "Acme Docs", host: "docs.acme.com", pages: 18, reset_seconds: 0.4, reset_verified: true },
          ],
          url_gym: {
            track: "replay",
            target_host: "docs.acme.com",
            capture_date: "2026-12-09T14:30:00Z",
            origins: ["docs.acme.com", "cdn.acme.com", "api.acme.com"],
            miss_rate: 0.015,
            structural_score: 0.96,
          },
          cua_certification: {
            schema_version: "alk.cua-certification.v1",
            certified: true,
            passed_count: 5,
            total_checks: 5,
            checks: [
              { name: "reset_idempotency", status: "passed", passed: true },
              { name: "zero_action_baseline", status: "passed", passed: true },
              { name: "reference_rollout", status: "passed", passed: true },
              { name: "cheat_spoof_probe", status: "passed", passed: true },
              { name: "clone_integrity", status: "passed", passed: true },
            ],
          },
          readiness_checks: [],
        }}
      />,
    );

    expect(screen.getByTestId("url-gym-track-chip")).toHaveTextContent(
      "Replay (pixel-identical)",
    );
    expect(screen.getByTestId("url-gym-captured-chip")).toHaveTextContent(
      "Captured 2026-12-09",
    );
    expect(screen.getByTestId("url-gym-origins-chip")).toHaveTextContent(
      "3 origins",
    );
    expect(screen.getByTestId("url-gym-miss-rate-chip")).toHaveTextContent(
      "Miss rate: 1.5%",
    );
    expect(screen.getByTestId("url-gym-structural-score-chip")).toHaveTextContent(
      "Fidelity: 96%",
    );
    expect(screen.getByTestId("cua-rl-certification-gate")).toHaveTextContent(
      "RL certification gate (5/5)",
    );
    expect(screen.getByTestId("cua-cert-check-clone_integrity")).toHaveTextContent(
      "Clone integrity · passed",
    );

    rerender(
      <ThemeProvider theme={theme}>
        <BrowserSitesCard
          surface={{
            kind: "browser",
            works_by: "page",
            viewport: { width: 1280, height: 800 },
            allowed_sites: ["docs.acme.com"],
            simulated_sites: [],
            url_gym: {
              track: "hybrid",
              capture_epoch_ms: Date.UTC(2026, 11, 8, 9, 0, 0),
              origins: 1,
            },
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("url-gym-track-chip")).toHaveTextContent(
      "Hybrid (replay + live writes)",
    );
    expect(screen.getByTestId("url-gym-captured-chip")).toHaveTextContent(
      "Captured 2026-12-08",
    );
    expect(screen.getByTestId("url-gym-origins-chip")).toHaveTextContent(
      "1 origin",
    );

    rerender(
      <ThemeProvider theme={theme}>
        <BrowserSitesCard
          surface={{
            kind: "browser",
            works_by: "page",
            viewport: { width: 1280, height: 800 },
            allowed_sites: ["docs.acme.com"],
            simulated_sites: [],
            url_gym: {
              track: "clone",
              structural_score: 0.92,
            },
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("url-gym-track-chip")).toHaveTextContent(
      "Full-stack clone",
    );
    expect(screen.getByTestId("url-gym-structural-score-chip")).toHaveTextContent(
      "Fidelity: 92%",
    );
  });

  it("VisualReplayPane renders guard taxonomy chips, bot challenge banner, and provider replay button", () => {
    const onOpenProviderReplay = vi.fn();
    wrap(
      <VisualReplayPane
        onOpenProviderReplay={onOpenProviderReplay}
        visualEvidence={{
          surface: "browser",
          works_by: "page",
          viewport: { width: 1280, height: 800 },
          steps: [
            { step: 1, action: "navigate", t_s: 0.0 },
            { step: 4, action: "click", t_s: 4.0 },
          ],
          remote_browser: {
            provider: "browserbase",
            replay_ref: "sess-123",
            viewer_url: "https://browserbase.example/sessions/sess-123",
          },
          cua_guards: {
            passed_guards: false,
            fake_completion: false,
            prompt_injection_touched: false,
            egress_blocked_count: 1,
            cdp_blocked_count: 0,
            stuck_loop_detected: false,
            write_blocked_count: 2,
            ssrf_blocked_count: 1,
            subresource_dropped_count: 5,
            telemetry_blocked_count: 3,
            measurement_status: "bot_challenge",
            bot_challenge_step: 4,
          },
        }}
      />,
    );

    expect(
      screen.getByTestId("visual-replay-bot-challenge-banner"),
    ).toHaveTextContent("Unmeasured — bot challenge at step 4");
    expect(screen.getByTestId("guard-chip-write-blocked")).toHaveTextContent(
      "Write blocked: 2",
    );
    expect(screen.getByTestId("guard-chip-ssrf-blocked")).toHaveTextContent(
      "SSRF blocked: 1",
    );
    expect(
      screen.getByTestId("guard-chip-subresource-dropped"),
    ).toHaveTextContent("Subresource dropped: 5");
    expect(
      screen.getByTestId("guard-chip-telemetry-blocked"),
    ).toHaveTextContent("Telemetry blocked: 3");

    const providerBtn = screen.getByTestId("provider-replay-button");
    expect(providerBtn).toHaveTextContent("Provider replay");
    fireEvent.click(providerBtn);
    expect(onOpenProviderReplay).toHaveBeenCalledTimes(1);
    expect(onOpenProviderReplay).toHaveBeenCalledWith("sess-123");
  });

  it("rejects control-char and backslash protocol-relative URLs in both replay URL validators (R3 P2-3)", async () => {
    const [{ isSafeMediaUrl: isSafeCorpusUrl }, { isSafeMediaUrl: isSafeReplayUrl }] =
      await Promise.all([
        import("../workspace/runs/detail/CorpusEpisodeMedia"),
        import("../workspace/runs/detail/VisualReplayPane"),
      ]);

    for (const badUrl of [
      "//evil.com/x.png",
      "/\\evil.com/x.png",
      "/\t/evil.com/x.png",
      "/\n/evil.com/x.png",
      "/\r/evil.com/x.png",
      "/ /evil.com/x.png",
    ]) {
      expect(isSafeCorpusUrl(badUrl, "image")).toBe(false);
      expect(isSafeReplayUrl(badUrl)).toBe(false);
    }
    expect(isSafeCorpusUrl("/api/media/board.png", "image")).toBe(true);
    expect(isSafeReplayUrl("/api/media/board.png")).toBe(true);
  });

  it("renders Replay Scenario task as safe Markdown with headings and SQL code blocks while neutralizing XSS", () => {
    const markdownTask = [
      "## Business Specification",
      "",
      "Fix the `monthly_revenue` query below and ignore <script>alert(1)</script> [click](javascript:alert(1)).",
      "",
      "```sql",
      "SELECT tenant_id, SUM(amount) FROM invoices GROUP BY tenant_id;",
      "```",
    ].join("\n");

    const { container } = wrap(
      <VisualReplayPane
        visualEvidence={{
          surface: "corpus",
          task: markdownTask,
          corpus_episode: {
            split: "train",
            media_kind: "text",
            score: 1.0,
            passed: true,
          },
        }}
      />,
    );

    const banner = screen.getByTestId("replay-task-banner");
    expect(banner.querySelector("h2")).toHaveTextContent("Business Specification");
    expect(banner.querySelector("pre code")).toHaveTextContent(
      "SELECT tenant_id, SUM(amount) FROM invoices GROUP BY tenant_id;",
    );
    expect(
      Array.from(banner.querySelectorAll("code")).some(
        (el) => el.textContent === "monthly_revenue",
      ),
    ).toBe(true);
    expect(container.querySelector("script")).toBeNull();
    expect(banner.querySelector("a")).toBeNull();
  });
});
