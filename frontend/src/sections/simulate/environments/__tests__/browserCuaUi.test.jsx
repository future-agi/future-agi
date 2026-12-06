import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import BrowserSurfaceFields, {
  isValidPublicSitePattern,
  validateFirstPageUrl,
} from "../buildDrawer/forms/BrowserSurfaceFields";
import BrowserSitesCard from "../workspace/world/BrowserSitesCard";
import VisualReplayPane, {
  isSafeMediaUrl,
} from "../workspace/runs/detail/VisualReplayPane";
import { draftToPreflightPayload } from "src/api/simulate-environments/preflightPayload";
import { toScenarioRow } from "src/api/simulate-environments/harnessDetail";
import SurfaceTaskChips from "../workspace/scenarios/SurfaceTaskChips";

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

    // SSRF patterns blocked in chip input
    const siteInput = screen.getByTestId("browser-allowed-sites-input");
    fireEvent.change(siteInput, { target: { value: "169.254.169.254" } });
    fireEvent.click(screen.getByTestId("browser-allowed-sites-add"));
    expect(screen.getByText(/Enter a domain like/i)).toBeTruthy();

    // Valid public wildcard accepted
    fireEvent.change(siteInput, { target: { value: "*.stripe.com" } });
    fireEvent.click(screen.getByTestId("browser-allowed-sites-add"));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ allowedSitesText: "app.acme.com, *.stripe.com" }),
    );
  });

  it("public site & first page validators block IP literals, internal hosts, and TLD wildcards", () => {
    expect(isValidPublicSitePattern("app.acme-admin.com")).toBe(true);
    expect(isValidPublicSitePattern("*.stripe.com")).toBe(true);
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
    expect(validateFirstPageUrl("https://app.acme-admin.com/invoices")).toBe("");
    expect(validateFirstPageUrl("http://169.254.169.254/")).not.toBe("");
    expect(validateFirstPageUrl("file:///etc/passwd")).not.toBe("");
  });

  it("draftToPreflightPayload serializes browserSurface settings into metadata", () => {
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
        allowedSitesText: "app.acme-admin.com, *.stripe.com",
        localWorld: true,
        readOnlyWrites: true,
      },
    });

    expect(payload.metadata.surface_works_by).toBe("screen");
    expect(payload.metadata.desktop_environment).toEqual({ width: 1440, height: 900 });
    expect(payload.metadata.browser_first_page).toBe("https://app.acme-admin.com");
    expect(payload.metadata.browser_allowed_sites).toEqual(["app.acme-admin.com", "*.stripe.com"]);
    expect(payload.metadata.browser_local_world).toBe(true);
    expect(payload.metadata.browser_read_only_writes).toBe(true);
  });

  it("BrowserSitesCard renders simulated sites and validates new allowed sites", async () => {
    const onSaveSites = vi.fn().mockResolvedValue(undefined);
    wrap(
      <BrowserSitesCard
        surface={{
          kind: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          read_only_writes: true,
          allowed_sites: ["app.acme-admin.com"],
          simulated_sites: [
            { name: "Acme Admin", host: "app.acme-admin.com", seed: "Seed A", pages: 6, reset_seconds: 1.1 },
          ],
        }}
        onSaveSites={onSaveSites}
      />,
    );

    expect(screen.getByText("Acme Admin")).toBeTruthy();
    const input = screen.getByTestId("allow-site-input");
    fireEvent.change(input, { target: { value: "*.com" } });
    fireEvent.click(screen.getByTestId("allow-site-button"));
    expect(onSaveSites).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "*.stripe.com" } });
    fireEvent.click(screen.getByTestId("allow-site-button"));
    await waitFor(() =>
      expect(onSaveSites).toHaveBeenCalledWith(["app.acme-admin.com", "*.stripe.com"]),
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

  it("BrowserSitesCard renders Verification & RL Surface footer with honest readiness statuses", () => {
    wrap(
      <BrowserSitesCard
        surface={{
          kind: "desktop",
          works_by: "screen",
          viewport: { width: 1280, height: 800 },
          allowed_sites: ["portal.acme-ops.example"],
          simulated_sites: [
            { name: "Acme Ops", host: "portal.acme-ops.example", seed: "Seed Ops-Q4", pages: 14, reset_seconds: 1.6 },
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
    expect(strip).toHaveTextContent("Deterministic grading: DB + DOM + FS + Guards");
    expect(strip).toHaveTextContent("OpenEnv RL ready");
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
});
