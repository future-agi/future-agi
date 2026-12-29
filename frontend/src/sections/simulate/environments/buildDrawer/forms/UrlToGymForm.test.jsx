import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const stubMatchMedia = () => {
  if (typeof window !== "undefined") {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      configurable: true,
      value: vi.fn().mockImplementation((query) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
  }
};
stubMatchMedia();
beforeEach(() => {
  stubMatchMedia();
});
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import * as harnessApi from "src/api/harness/harness";
import {
  draftToPreflightPayload,
  environmentNameFor,
} from "src/api/simulate-environments/preflightPayload";
import {
  STAGE_STATE,
  canceledProgress,
  stageState,
  stages,
} from "src/pages/dashboard/harness/harnessShared";
import { prepareSourceForBuild } from "../../hooks/prepareSourceForBuild";
import {
  CAPTURE_FAILURE_COPY,
  URL_GYM_CAPTURE_STAGES,
  jobToBuildProgress,
} from "../../buildEnvironment/buildPipeline.constants";
import {
  BUILD_STEP_TOTAL,
  stepOfStage,
  stopSentence,
} from "../../workspace/buildSteps";
import { CATALOG_ITEMS } from "../buildDrawerCatalog";
import { FORMS_BY_PANEL } from "./formsByPanel";
import UrlToGymForm, {
  MAX_EXTRA_ORIGINS,
  MAX_OPENAPI_BYTES,
  URL_TO_GYM_LOGIN_SECRET_ALIAS,
  clampMaxStates,
  parseExtraOrigins,
  validateWebsiteUrl,
} from "./UrlToGymForm";

const theme = createTheme();

function renderForm() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <UrlToGymForm />
        </ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("UrlToGymForm validation helpers", () => {
  it("validates public https:// website URLs and rejects http://, IP literals, and localhost", () => {
    expect(validateWebsiteUrl("")).toBe("");
    expect(validateWebsiteUrl("http://docs.acme.com/")).toMatch(/https:\/\//i);
    expect(validateWebsiteUrl("https://169.254.169.254/latest/meta-data")).not.toBe("");
    expect(validateWebsiteUrl("https://localhost/app")).not.toBe("");
    expect(validateWebsiteUrl("https://app.internal/")).not.toBe("");
    expect(validateWebsiteUrl("https://docs.acme.com/")).toBe("");
  });

  it("clamps max states strictly to 5..50 with default 50", () => {
    expect(clampMaxStates("")).toBe(50);
    expect(clampMaxStates("2")).toBe(5);
    expect(clampMaxStates("5")).toBe(5);
    expect(clampMaxStates("24")).toBe(24);
    expect(clampMaxStates("200")).toBe(50);
  });

  it("parses and validates extra origins via public host rules", () => {
    expect(parseExtraOrigins("cdn.acme.com, api.acme.com")).toEqual({
      items: ["cdn.acme.com", "api.acme.com"],
      invalid: [],
    });
    expect(parseExtraOrigins("169.254.169.254, *.acme.com, localhost").invalid).toEqual([
      "169.254.169.254",
      "*.acme.com",
      "localhost",
    ]);
  });

  it("registers UrlToGymForm in FORMS_BY_PANEL and CATALOG_ITEMS", () => {
    expect(FORMS_BY_PANEL.urlToGym).toBe(UrlToGymForm);
    const entry = CATALOG_ITEMS.find((item) => item.id === "url_to_gym");
    expect(entry).toMatchObject({
      id: "url_to_gym",
      tab: "other",
      name: "Website URL (URL-to-Gym)",
      setup: { panel: "urlToGym", title: "Website URL (URL-to-Gym)" },
    });
  });
});

describe("UrlToGymForm interactive behavior", () => {
  it("gates Run preflight on valid https:// URL and authorization attestation checkbox", () => {
    renderForm();

    const urlInput = screen.getByTestId("url-to-gym-url-input");
    const attestation = screen.getByTestId("url-to-gym-attestation-checkbox");
    const runBtn = screen.getByRole("button", { name: "Run preflight" });

    expect(runBtn).toBeDisabled();

    // http:// rejected
    fireEvent.change(urlInput, { target: { value: "http://docs.acme.com/" } });
    fireEvent.click(attestation);
    expect(screen.getByRole("alert")).toHaveTextContent(/https:\/\//i);
    expect(runBtn).toBeDisabled();

    // Valid URL without attestation -> still disabled
    fireEvent.click(attestation);
    fireEvent.change(urlInput, { target: { value: "https://docs.acme.com/" } });
    expect(attestation).not.toBeChecked();
    expect(runBtn).toBeDisabled();

    // Attestation checked -> enabled
    fireEvent.click(attestation);
    expect(attestation).toBeChecked();
    expect(runBtn).toBeEnabled();
  });

  it("supports Auto/Replay/Hybrid/Clone mode toggle and rejects >1 MiB OpenAPI specs", async () => {
    const preflightSpy = vi
      .spyOn(harnessApi, "preflightHarnessJob")
      .mockResolvedValue({ ready_to_submit: false });

    renderForm();

    const urlInput = screen.getByTestId("url-to-gym-url-input");
    const attestation = screen.getByTestId("url-to-gym-attestation-checkbox");
    const modeGroup = screen.getByTestId("url-to-gym-mode");
    const openapiInput = screen.getByTestId("url-to-gym-openapi-input");
    const runBtn = screen.getByRole("button", { name: "Run preflight" });

    fireEvent.change(urlInput, { target: { value: "https://docs.acme.com/" } });
    fireEvent.click(attestation);

    // Verify all 4 mode buttons exist and toggle cleanly
    expect(within(modeGroup).getByRole("button", { name: "Auto" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    for (const label of ["Replay", "Hybrid", "Clone"]) {
      const btn = within(modeGroup).getByRole("button", { name: label });
      fireEvent.click(btn);
      expect(btn).toHaveAttribute("aria-pressed", "true");
    }
    fireEvent.click(within(modeGroup).getByRole("button", { name: "Hybrid" }));

    // Oversized OpenAPI paste (> 1 MiB) blocks submit with inline error
    const oversized = "a".repeat(MAX_OPENAPI_BYTES + 1);
    fireEvent.change(openapiInput, { target: { value: oversized } });
    expect(screen.getByRole("alert")).toHaveTextContent(/1 MiB/i);
    expect(runBtn).toBeDisabled();

    // Valid OpenAPI paste unblocks submit
    const validSpec = '{"openapi":"3.0.3","info":{"title":"Acme","version":"1.0.0"}}';
    fireEvent.change(openapiInput, { target: { value: validSpec } });
    expect(runBtn).toBeEnabled();

    fireEvent.click(runBtn);
    await waitFor(() => expect(preflightSpy).toHaveBeenCalledTimes(1));
    expect(preflightSpy.mock.calls[0][0]).toMatchObject({
      source: {
        kind: "website",
        website: {
          url: "https://docs.acme.com/",
          mode: "hybrid",
          openapi_spec: validSpec,
          max_states: 50,
          capture_write_policy: "block",
          authorization_attested: true,
          target_is_test_tenant: false,
        },
      },
      agent: {
        connector: "auto",
        config: {},
        secret_refs: {},
      },
    });
  });

  it("handles Advanced settings: extra origins validation, max states clamping, and sandbox test-tenant toggle", async () => {
    const preflightSpy = vi
      .spyOn(harnessApi, "preflightHarnessJob")
      .mockResolvedValue({ ready_to_submit: false });

    renderForm();

    fireEvent.change(screen.getByTestId("url-to-gym-url-input"), {
      target: { value: "https://docs.acme.com/" },
    });
    fireEvent.click(screen.getByTestId("url-to-gym-attestation-checkbox"));

    // Open Advanced section
    fireEvent.click(screen.getByTestId("url-to-gym-advanced-toggle"));

    // Sandbox test-tenant writes toggle is disabled until login credential is provided
    const sandboxBox = screen.getByTestId("url-to-gym-sandbox-tenant-toggle");
    const sandboxSwitch = within(sandboxBox).getByRole("checkbox");
    expect(sandboxSwitch).toBeDisabled();
    expect(sandboxBox).toHaveTextContent(
      /Only enable against a dedicated test tenant; production writes stay blocked by default\./i,
    );

    // Extra origins rejects invalid hosts and >10 origins
    const originsInput = screen.getByTestId("url-to-gym-extra-origins-input");
    fireEvent.change(originsInput, { target: { value: "169.254.169.254" } });
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeDisabled();

    const elevenOrigins = Array.from(
      { length: MAX_EXTRA_ORIGINS + 1 },
      (_, idx) => `s${idx}.acme.com`,
    ).join(", ");
    fireEvent.change(originsInput, { target: { value: elevenOrigins } });
    expect(screen.getByRole("button", { name: "Run preflight" })).toBeDisabled();

    fireEvent.change(originsInput, {
      target: { value: "cdn.acme.com, api.acme.com" },
    });

    // Max states clamps 200 -> 50 and 2 -> 5
    const maxStatesInput = screen.getByTestId("url-to-gym-max-states-input");
    fireEvent.change(maxStatesInput, { target: { value: "200" } });
    fireEvent.blur(maxStatesInput);
    expect(maxStatesInput).toHaveValue("50");

    fireEvent.change(maxStatesInput, { target: { value: "2" } });
    fireEvent.blur(maxStatesInput);
    expect(maxStatesInput).toHaveValue("5");

    // Provide site login credential -> sandbox toggle enables
    fireEvent.change(screen.getByLabelText("Site login credential (optional)"), {
      target: { value: '{"username":"qa@acme.com","password":"secret"}' },
    });
    expect(sandboxSwitch).toBeEnabled();
    fireEvent.click(sandboxSwitch);
    expect(sandboxSwitch).toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    await waitFor(() => expect(preflightSpy).toHaveBeenCalledTimes(1));

    expect(preflightSpy.mock.calls[0][0]).toMatchObject({
      source: {
        kind: "website",
        website: {
          url: "https://docs.acme.com/",
          mode: "auto",
          auth_secret_alias: URL_TO_GYM_LOGIN_SECRET_ALIAS,
          extra_origins: ["cdn.acme.com", "api.acme.com"],
          max_states: 5,
          capture_write_policy: "sandbox_tenant",
          authorization_attested: true,
          target_is_test_tenant: true,
        },
      },
      credential_values: {
        [URL_TO_GYM_LOGIN_SECRET_ALIAS]:
          '{"username":"qa@acme.com","password":"secret"}',
      },
    });
  });
});

describe("URL-to-Gym source preparation & preflight payload", () => {
  it("moves authCredential into credentialValues.TARGET_SITE_LOGIN and strips it from draft", async () => {
    const prepared = await prepareSourceForBuild({
      kind: "website",
      provider: "website",
      url: "https://docs.acme.com/",
      mode: "replay",
      authCredential: "qa@acme.com:super-secret",
      authSecretAlias: URL_TO_GYM_LOGIN_SECRET_ALIAS,
      authorizationAttested: true,
    });

    expect(prepared.credentialValues).toEqual({
      TARGET_SITE_LOGIN: "qa@acme.com:super-secret",
    });
    expect(prepared.draft.authCredential).toBeUndefined();
    expect(prepared.draft.authSecretAlias).toBe(URL_TO_GYM_LOGIN_SECRET_ALIAS);
  });

  it("maps website draft to schema-valid source.kind='website' payload and skips invalid drafts", () => {
    expect(
      environmentNameFor({ kind: "website", url: "https://docs.acme.com/guide" }),
    ).toBe("docs.acme.com");

    expect(
      draftToPreflightPayload({
        kind: "website",
        url: "http://docs.acme.com/",
        authorizationAttested: true,
      }),
    ).toEqual({ skipped: "Website URL must use https://" });

    expect(
      draftToPreflightPayload({
        kind: "website",
        url: "https://docs.acme.com/",
        authorizationAttested: false,
      }),
    ).toEqual({
      skipped: "Confirm that you own or are authorized to test this website",
    });

    const { payload } = draftToPreflightPayload({
      kind: "website",
      url: "https://docs.acme.com/",
      mode: "clone",
      authSecretAlias: "TARGET_SITE_LOGIN",
      openapiSpec: "openapi: 3.0.3",
      extraOrigins: ["cdn.acme.com"],
      maxStates: 30,
      captureWritePolicy: "sandbox_tenant",
      authorizationAttested: true,
      targetIsTestTenant: true,
      secret_refs: {},
    });

    expect(payload).toMatchObject({
      metadata: {
        name: "docs.acme.com",
        authoring_key: "docs.acme.com",
      },
      source: {
        kind: "website",
        website: {
          url: "https://docs.acme.com/",
          mode: "clone",
          auth_secret_alias: "TARGET_SITE_LOGIN",
          openapi_spec: "openapi: 3.0.3",
          extra_origins: ["cdn.acme.com"],
          max_states: 30,
          capture_write_policy: "sandbox_tenant",
          authorization_attested: true,
          target_is_test_tenant: true,
        },
      },
      agent: {
        connector: "auto",
        config: {},
        secret_refs: {},
      },
    });
  });
});

describe("URL-to-Gym capture stages and failure copy", () => {
  it("tracks capturing_site, classifying_site, and compiling_replay in stages, buildSteps, and jobToBuildProgress", () => {
    expect(URL_GYM_CAPTURE_STAGES.map((s) => s.stage)).toEqual([
      "capturing_site",
      "classifying_site",
      "compiling_replay",
    ]);
    expect(BUILD_STEP_TOTAL).toBe(12);

    const understandIdx = stages.indexOf("understanding_agent");
    const captureIdx = stages.indexOf("capturing_site");
    const classifyIdx = stages.indexOf("classifying_site");
    const compileIdx = stages.indexOf("compiling_replay");
    const genEnvIdx = stages.indexOf("generating_environment");

    expect(captureIdx).toBe(understandIdx + 1);
    expect(classifyIdx).toBe(captureIdx + 1);
    expect(compileIdx).toBe(classifyIdx + 1);
    expect(genEnvIdx).toBe(compileIdx + 1);

    // stepOfStage never returns null for capture stages
    expect(stepOfStage("capturing_site")).toMatchObject({
      no: 1,
      label: "Capturing website",
    });
    expect(stepOfStage("classifying_site")).toMatchObject({
      no: 1,
      label: "Classifying capture",
    });
    expect(stepOfStage("compiling_replay")).toMatchObject({
      no: 2,
      label: "Compiling offline replay",
    });

    // Active capture stages remain running under the understand milestone
    for (const activeStage of [
      "capturing_site",
      "classifying_site",
      "compiling_replay",
    ]) {
      const progress = jobToBuildProgress({
        status: { stage: activeStage },
        events: [],
      });
      expect(progress).toEqual({ done: [], running: true, failure: null });
      expect(stageState({ stage: activeStage }, stages.indexOf(activeStage))).toBe(
        STAGE_STATE.ACTIVE,
      );
    }

    // Advancing to generating_environment credits the understand milestone
    expect(
      jobToBuildProgress({
        status: { stage: "generating_environment" },
        events: [],
      }).done,
    ).toEqual(["understand"]);

    // Canceled progress recognizes capture stage events
    const canceled = canceledProgress([
      { type: "harness.stage.started", payload: { stage: "capturing_site" } },
      { type: "harness.stage.completed", payload: { stage: "capturing_site" } },
      { type: "harness.stage.started", payload: { stage: "classifying_site" } },
    ]);
    expect(canceled.doneStages.has("capturing_site")).toBe(true);
    expect(stages[canceled.stoppedAt]).toBe("classifying_site");
  });

  it("resolves CAPTURE_FAILURE_COPY for capture_mfa_required, capture_bot_wall, and capture_unsupported_auth", () => {
    const cases = [
      "capture_mfa_required",
      "capture_bot_wall",
      "capture_unsupported_auth",
    ];

    for (const code of cases) {
      const expected = CAPTURE_FAILURE_COPY[code];
      const job = {
        status: {
          stage: "failed",
          failure: {
            stage: "capturing_site",
            code,
            message: "raw backend detail",
          },
        },
        events: [],
      };
      const out = jobToBuildProgress(job);
      expect(out.running).toBe(false);
      expect(out.failure).toMatchObject({
        stepId: "understand",
        code,
        title: expected.title,
        detail: expected.detail,
        retryable: expected.retryable,
      });

      const step = stepOfStage("capturing_site");
      expect(stopSentence(job.status, step)).toBe(expected.detail);
    }
  });
});
