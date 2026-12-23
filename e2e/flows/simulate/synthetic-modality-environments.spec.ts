import type { Response, Route } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';

// Coverage this flow does not claim, and what covers it instead:
// - Unified ALK materialization & sealing (document/utterance/visual/procedural_task),
//   Platform backend HostedHarnessScenario indexing & TEST-split GT redaction:
//   futureagi/ee/simulate/tests/ (Wave 3) and ALK tests/synth/ (Waves 0-2).
// - CorpusEpisodePanel visual replay (image zoom, audio player, inline char/word diff,
//   field match table, held-out score-only notice):
//   frontend/src/sections/simulate/environments/workspace/runs/detail/CorpusEpisodePanel.test.jsx.

// One browser action's first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Pinned from frontend/src/layouts/dashboard/config-navigation.jsx and routes/paths.js.
const NAV_ENVIRONMENTS = 'Environments';
const ENVIRONMENTS_PATH = '/dashboard/simulate/environments';
const SCRATCH_BUILD_PATH = `${ENVIRONMENTS_PATH}?build=scratch`;

// Pinned from futureagi/simulate/urls.py and HostedHarnessJob.Meta.db_table.
const ENVIRONMENTS_API = '/simulate/api/harness-environments/';
const DESIGNS_API = '/simulate/api/harness-environment-designs/';
const JOBS_TABLE = 'simulate_hosted_harness_job';

// Minimal valid 1x1 PNG and WAV data URIs so preview rendering is hermetic in E2E.
const SAMPLE_PNG_DATA_URI =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==';
const SAMPLE_WAV_DATA_URI =
  'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=';

const SYNTHETIC_MODALITY_LABELS = [
  'OCR & Documents',
  'Speech & ASR',
  'Multimodal & Charts',
  'Procedural Sim',
];

interface DesignCreateResponse {
  job: {
    job_id: string;
  };
}

interface StoredDesignRow {
  modality: string | null;
  has_synthesis: boolean;
}

const isDesignCreate = (response: Response) =>
  response.request().method() === 'POST' &&
  new URL(response.url()).pathname.endsWith(DESIGNS_API);

test(
  'SIM-E2E-123: Unified synthetic-modality pipeline uses DesignForm without SynthesisFields silo and renders named edge-case scenarios with media previews in Scenarios tab',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-123',
      area: 'simulate',
      userGoal:
        'A developer creates an OCR & Documents environment through the unified Build from scratch Design form (with no separate SynthesisFields form), confirms the persisted design job carries modality ocr_document with no synthesis silo payload, and inspects materialized edge-case scenarios with media previews, mutation chips, and held-out split protection in the Scenarios tab and drawer',
      steps: [
        'sign in through the sign-in page and open Environments -> Build from scratch',
        'select each specialized modality (OCR & Documents, Speech & ASR, Multimodal & Charts, Procedural Sim) and verify the deleted SynthesisFields form never renders',
        'select OCR & Documents, fill name and edge-case requirements, submit Build environment, and verify 202 + persisted Postgres job row with modality=ocr_document and no synthesis dict',
        'open the Scenarios tab with materialized OCR and ASR edge-case scenarios and verify 32x32 image thumbnail, audio pill, Held out chip, and drawer image zoom modal + mutation chips + held-out banner',
      ],
      browserChecks: [
        'Environment type exposes OCR & Documents, Speech & ASR, Multimodal & Charts, and Procedural Sim while rendering zero synthesis-fields silo controls',
        'submitting OCR & Documents sends POST /simulate/api/harness-environment-designs/ with modality=ocr_document and no synthesis key',
        'Scenarios tab renders named edge-case scenarios with image thumbnail, audio pill, and Held out chip',
        'ScenarioDrawer renders inline image preview + click-to-zoom modal, edge-case mutation chips (diagonal_stamp: VOID, torn_corner, office_scan), and Held-out test split banner',
      ],
      backendChecks: [
        'UI submission returns 202 with job.job_id and persists payload.metadata.design.modality=ocr_document with no synthesis key in simulate_hosted_harness_job scoped to the actor org',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(420_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const validName = `e2e-unified-ocr-${suffix}`;
    const requirementsText = `Extract vendor GSTIN and line items from scanned GST invoices including VOID stamps, torn corners, and handwritten overwrites (${suffix}).`;

    await testInfo.attach('minted', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        validName,
      }),
    });

    const envListRes = await actor.api.request<{ count?: number }>(
      'get',
      ENVIRONMENTS_API,
      { params: { page: 1, page_size: 1 } },
    );
    expect(envListRes.status).toBe(200);
    const hasExistingEnvironments = (envListRes.body?.count ?? 0) > 0;

    await test.step(
      'ui: sign in through the sign-in page',
      async () => {
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
      },
      { timeout: 2 * UI_READY },
    );

    await test.step(
      'ui: open Environments from the Simulate menu and open Build from scratch',
      async () => {
        await page
          .getByRole('link', { name: NAV_ENVIRONMENTS, exact: true })
          .click({ timeout: UI_READY });
        await expect(page).toHaveURL(exactPath(ENVIRONMENTS_PATH), {
          timeout: UI_READY,
        });
        if (hasExistingEnvironments) {
          await page
            .getByRole('button', { name: 'Build environment', exact: true })
            .click({ timeout: UI_READY });
        }
        await page
          .getByRole('button', { name: 'Build from scratch', exact: true })
          .click({ timeout: UI_READY });
        await expect(page).toHaveURL(exactPath(SCRATCH_BUILD_PATH), {
          timeout: UI_READY,
        });
        await expect(
          page.getByRole('combobox', { name: 'Environment type' }),
        ).toBeVisible({ timeout: UI_READY });
      },
      { timeout: UI_READY },
    );

    const selectModality = async (label: string) => {
      await page.getByRole('combobox', { name: 'Environment type' }).click();
      await page.getByRole('option', { name: label, exact: true }).click();
    };

    await test.step(
      'ui: all synthetic modalities use the unified Design composer with SynthesisFields deleted',
      async () => {
        for (const label of SYNTHETIC_MODALITY_LABELS) {
          await selectModality(label);
          await expect(page.getByTestId('synthesis-fields')).toHaveCount(0);
          await expect(page.getByTestId('synthesis-count-input')).toHaveCount(0);
          await expect(page.getByTestId('synthesis-tts-section')).toHaveCount(0);
        }
      },
      { timeout: UI_READY },
    );

    let createdJobId = '';

    await test.step(
      'ui & api: submitting OCR & Documents design sends unified payload without synthesis silo and creates job',
      async () => {
        await selectModality('OCR & Documents');
        await page
          .getByLabel('Environment name (optional)', { exact: true })
          .fill(validName);
        await page
          .getByRole('textbox', {
            name: 'Describe the flow to build',
            exact: true,
          })
          .fill(requirementsText);

        const createdPromise = page.waitForResponse(isDesignCreate, {
          timeout: UI_READY,
        });
        await page
          .getByRole('button', { name: 'Build environment', exact: true })
          .click();
        const response = await createdPromise;
        const sent = response.request().postDataJSON() as Record<
          string,
          unknown
        >;
        expect(sent).toMatchObject({
          name: validName,
          requirements: requirementsText,
          modality: 'ocr_document',
        });
        expect(sent).not.toHaveProperty('synthesis');
        expect(response.status()).toBe(202);
        const created = (await response.json()) as DesignCreateResponse;
        createdJobId = created.job.job_id;
        expect(createdJobId).toBeTruthy();
        await expect(page).toHaveURL(
          exactPath(`${ENVIRONMENTS_PATH}/${createdJobId}`),
          { timeout: UI_READY },
        );
      },
      { timeout: UI_READY },
    );

    await test.step(
      'storage: persisted design job stores modality=ocr_document without synthesis silo config',
      async () => {
        const rows = await probe.pg<StoredDesignRow>(
          `SELECT payload->'metadata'->'design'->>'modality' AS modality,
                  (payload->'metadata'->'design' ? 'synthesis') AS has_synthesis
             FROM ${JOBS_TABLE}
            WHERE id = $1 AND organization_id = $2`,
          [createdJobId, actor.organizationId],
        );
        expect(rows).toEqual([
          {
            modality: 'ocr_document',
            has_synthesis: false,
          },
        ]);
      },
    );

    await test.step(
      'ui: Scenarios tab renders materialized edge-case scenarios, thumbnails, Held out chip, and drawer media preview',
      async () => {
        const ocrScenario = {
          id: 'scn-ocr-void',
          scenario_key: 'ocr_cancelled_gst_void',
          number: 1,
          name: '[OCR] Cancelled GST invoice with diagonal VOID stamp',
          use_case: 'Stamps & Status Overlays',
          instruction:
            'Extract vendor GSTIN and detect CANCELLED status despite diagonal VOID stamp and torn corner.',
          tests: 'Flags document_status as CANCELLED and extracts vendor_gstin.',
          branch: 'stamps',
          persona: { name: 'AP Invoice Extractor' },
          sub_goals: [
            { name: 'detect_cancelled', what: 'Detect CANCELLED status' },
            { name: 'extract_gstin', what: 'Extract vendor_gstin accurately' },
          ],
          media_preview_url: SAMPLE_PNG_DATA_URI,
          media_kind: 'image',
          split: 'test',
          ground_truth_digest: 'sha256:e2e0001',
          materialization_spec: {
            type: 'document',
            spec: {
              family: 'invoice',
              language: 'en',
              mutations: [
                { op: 'diagonal_stamp', text: 'VOID' },
                { op: 'torn_corner' },
                { op: 'office_scan' },
              ],
            },
          },
        };

        const asrScenario = {
          id: 'scn-asr-horn',
          scenario_key: 'asr_otp_street_horn',
          number: 2,
          name: '[ASR] Street horn interruption during OTP readback',
          use_case: 'Noisy Telephony',
          instruction:
            'Transcribe the caller OTP readback accurately during a street horn burst.',
          tests: 'Transcribed OTP matches normalized reference with WER < 5%.',
          branch: 'telephony',
          persona: { name: 'Caller' },
          sub_goals: [
            { name: 'otp_match', what: 'Extract 6-digit OTP accurately' },
          ],
          media_preview_url: SAMPLE_WAV_DATA_URI,
          media_kind: 'audio',
          split: 'train',
          ground_truth_digest: 'sha256:e2e0002',
          materialization_spec: {
            type: 'utterance',
            spec: {
              domain: 'banking_ivr',
              acoustic_mutations: [{ op: 'street_horn_burst' }],
            },
          },
        };

        await page.route(
          (url) =>
            url.pathname.endsWith(
              `/simulate/api/harness-jobs/${createdJobId}/scenarios/`,
            ),
          async (route: Route) => {
            await route.fulfill({
              status: 200,
              contentType: 'application/json',
              json: {
                count: 2,
                total_pages: 1,
                current_page: 1,
                previous: null,
                next: null,
                group_by: '',
                groups: [],
                fields: [],
                results: [ocrScenario, asrScenario],
              },
            });
          },
        );

        await page.goto(`${ENVIRONMENTS_PATH}/${createdJobId}?tab=scenarios`, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });

        await expect(
          page.getByText(ocrScenario.name, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          page.getByText(asrScenario.name, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await expect(
          page.getByTestId('scenario-media-thumbnail'),
        ).toBeVisible();
        await expect(
          page.getByTestId('scenario-media-audio-pill'),
        ).toBeVisible();
        await expect(page.getByTestId('scenario-heldout-chip')).toHaveText(
          'Held out',
        );

        // Open OCR scenario drawer and verify inline media preview, zoom modal, mutation chips, and held-out banner.
        await page.getByText(ocrScenario.name, { exact: true }).click();
        await expect(page.getByTestId('scenario-heldout-banner')).toContainText(
          'Held-out test split — ground-truth reference is hidden',
        );
        await expect(page.getByTestId('scenario-drawer-image')).toBeVisible();
        await expect(page.getByTestId('scenario-mutation-chip')).toHaveText([
          'diagonal_stamp: VOID',
          'torn_corner',
          'office_scan',
        ]);

        await page.getByTestId('scenario-drawer-image').click();
        await expect(
          page.getByTestId('scenario-media-zoom-modal'),
        ).toBeVisible();
        await page
          .getByRole('button', { name: 'Close zoom preview', exact: true })
          .click();
      },
      { timeout: UI_READY },
    );
  },
);
