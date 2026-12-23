import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';

// Coverage this flow does not claim, and what covers it instead:
// - Sealed synthetic corpus tarball verification, S3/MinIO object staging under
//   synthetic/{org_id}/{snapshot12}/, HarnessCorpusSource(provider="platform") upsert,
//   and worker-local solver-backed procedural_sim generation:
//   futureagi/simulate/tests/test_synthetic_corpora.py.
// - Server-side held-out split reference redaction in build_visual_evidence and
//   CorpusEpisodePanel visual replay (image zoom, audio player, inline char/word diff,
//   field match table, held-out score-only notice):
//   futureagi/simulate/tests/test_browser_surface_corpus_replay.py and
//   frontend/src/sections/simulate/environments/workspace/runs/detail/CorpusEpisodePanel.test.jsx.

// One browser action's first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Pinned from frontend/src/layouts/dashboard/config-navigation.jsx and routes/paths.js.
const NAV_ENVIRONMENTS = 'Environments';
const ENVIRONMENTS_PATH = '/dashboard/simulate/environments';
const SCRATCH_BUILD_PATH = `${ENVIRONMENTS_PATH}?build=scratch`;

// Pinned from futureagi/simulate/urls.py (harness-environment-designs, harness-environments)
// and futureagi/simulate/models/hosted_harness.py (HostedHarnessJob.Meta.db_table).
const ENVIRONMENTS_API = '/simulate/api/harness-environments/';
const DESIGNS_API = '/simulate/api/harness-environment-designs/';
const JOBS_TABLE = 'simulate_hosted_harness_job';

// Pinned from frontend/src/pages/dashboard/harness/SynthesisFields.jsx.
const OCR_DOMAINS = [
  'Invoice',
  'Receipt',
  'Table',
  'KYC form',
  'Article',
  'Bank statement',
  'LaTeX sheet',
  'Indic letter',
];
const MULTIMODAL_DOMAINS = [
  'Charts',
  'UI screens',
  'Mixed',
  'Design briefs',
  'Watercolour briefs',
];
const PROCEDURAL_DOMAINS = ['PortSim', 'AirOps', 'Wordle', 'Cards'];
const ALLOWED_TTS_LABELS = [
  'Platform default (Vertex / Cartesia)',
  'Vertex TTS',
  'Gemini TTS',
  'Cartesia',
];
const TTS_POLICY_NOTE =
  'Cloud-TTS corpora default to evaluation-only under provider terms.';
const COUNT_ERROR_TEXT = 'Enter a whole number between 1 and 2000.';

interface DesignCreateResponse {
  job: {
    job_id: string;
  };
}

interface StoredDesignRow {
  modality: string | null;
  domain: string | null;
  count: string | null;
  perturb_profile: string | null;
}

const isDesignCreate = (response: Response) =>
  response.request().method() === 'POST' &&
  new URL(response.url()).pathname.endsWith(DESIGNS_API);

test(
  'SIM-E2E-123: Synthetic modality design form renders dynamic modality controls, excludes OpenAI and ElevenLabs, enforces API validation, and submits a synthetic design job',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-123',
      area: 'simulate',
      userGoal:
        'A developer configures synthetic modality environments (OCR & Documents, Speech & ASR, Multimodal & Charts, Procedural Sim) from Build from scratch, verifies dynamic domains, bounded task counts, and OpenAI/ElevenLabs exclusion, confirms API validation rejects invalid synthesis requests without writing rows, and submits an OCR & Documents design persisted to Postgres',
      steps: [
        'sign in through the sign-in page and open Environments from the Simulate menu',
        'open Build from scratch and select OCR & Documents in Environment type',
        'verify SynthesisFields renders default Invoice domain, all 8 OCR domains, default count 100 with out-of-bounds validation, Languages with en chip, Perturbation profile, and no TTS selector',
        'switch Environment type to Speech & ASR and verify Clinic intake domain, evaluation-only TTS policy note, exact auto/Vertex/Gemini/Cartesia TTS options, and zero OpenAI or ElevenLabs options',
        'switch Environment type to Multimodal & Charts and Procedural Sim and verify dynamic domains and no TTS selector',
        'call POST /simulate/api/harness-environment-designs/ with ElevenLabs TTS, OpenAI TTS, non-synthetic chat + synthesis, and out-of-bounds count 2001 and verify 400 validation errors with 0 rows written',
        'select OCR & Documents in the UI, fill a minted name, requirements, and task count 25, click Build environment, and verify the 202 response and persisted Postgres job payload',
      ],
      browserChecks: [
        'OCR & Documents displays SynthesisFields with domain Invoice, 8 OCR domain options, bounded count (1..2000) disabling submit at 5000, Languages (en), Perturbation profile (clean), and no TTS section',
        'Speech & ASR displays the TTS provider selector with Platform default (Vertex / Cartesia), Vertex TTS, Gemini TTS, and Cartesia options, zero OpenAI or ElevenLabs options, and the evaluation-only policy note',
        'Multimodal & Charts lists [Charts, UI screens, Mixed, Design briefs, Watercolour briefs] and Procedural Sim lists [PortSim, AirOps, Wordle, Cards], both without TTS controls',
        'submitting the OCR & Documents form sends POST /simulate/api/harness-environment-designs/ with modality ocr_document and synthesis config and navigates to /dashboard/simulate/environments/<job_id>',
      ],
      backendChecks: [
        'POST /simulate/api/harness-environment-designs/ returns 400 rejecting ElevenLabs TTS with a ToS explanation and rejecting unsupported OpenAI TTS, writing 0 rows to simulate_hosted_harness_job',
        'POST /simulate/api/harness-environment-designs/ returns 400 when synthesis is sent for non-synthetic modality chat or when count exceeds 2000, writing 0 rows',
        'UI submission returns 202 with job.job_id and persists payload.metadata.design modality=ocr_document, domain=invoice, count=25, perturb_profile=clean in simulate_hosted_harness_job scoped to the actor org',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // 6 browser steps (each bounded by UI_READY) + API/Postgres checks + headroom.
    test.setTimeout(420_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const validName = `e2e-synth-${suffix}`;
    const rejectedElevenName = `e2e-synth-eleven-${suffix}`;
    const rejectedOpenAiName = `e2e-synth-openai-${suffix}`;
    const rejectedChatName = `e2e-synth-chat-${suffix}`;
    const rejectedCountName = `e2e-synth-count-${suffix}`;
    const requirementsText = `Synthesize invoice OCR extraction tasks in English (${suffix}).`;

    await testInfo.attach('minted', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        validName,
        rejectedElevenName,
        rejectedOpenAiName,
        rejectedChatName,
        rejectedCountName,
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

    const synthesisFields = page.getByTestId('synthesis-fields');

    await test.step(
      'ui: OCR & Documents renders SynthesisFields with invoice domain, bounded count, languages, perturb profile, and no TTS',
      async () => {
        await selectModality('OCR & Documents');
        await expect(synthesisFields).toBeVisible({ timeout: UI_READY });
        await expect(page.getByTestId('synthesis-domain-input')).toHaveValue(
          'invoice',
        );
        await expect(page.getByTestId('synthesis-count-input')).toHaveValue(
          '100',
        );
        await expect(page.getByTestId('synthesis-perturb-input')).toHaveValue(
          'clean',
        );
        await expect(
          page.getByLabel('Languages', { exact: true }),
        ).toBeVisible();
        await expect(
          synthesisFields.getByText('en', { exact: true }),
        ).toBeVisible();
        await expect(page.getByTestId('synthesis-tts-section')).toHaveCount(0);

        await page.getByRole('combobox', { name: 'Domain' }).click();
        const ocrListbox = page.getByRole('listbox');
        await expect(ocrListbox.getByRole('option')).toHaveText(OCR_DOMAINS);
        await ocrListbox.getByRole('option', { name: 'Invoice', exact: true }).click();

        // Out-of-bounds task count shows validation error and disables submit even when requirements are filled.
        await page
          .getByRole('textbox', { name: 'Describe the flow to build', exact: true })
          .fill(requirementsText);
        const countInput = page.getByTestId('synthesis-count-input');
        await countInput.fill('5000');
        await expect(countInput).toHaveAttribute('aria-invalid', 'true');
        await expect(page.getByText(COUNT_ERROR_TEXT, { exact: true })).toBeVisible();
        await expect(
          page.getByRole('button', { name: 'Build environment', exact: true }),
        ).toBeDisabled();

        await countInput.fill('100');
        await expect(countInput).toHaveAttribute('aria-invalid', 'false');
        await expect(
          page.getByRole('button', { name: 'Build environment', exact: true }),
        ).toBeEnabled();
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: Speech & ASR shows TTS provider selector (auto/Vertex/Gemini/Cartesia, zero OpenAI or ElevenLabs) and evaluation-only note',
      async () => {
        await selectModality('Speech & ASR');
        await expect(page.getByTestId('synthesis-domain-input')).toHaveValue(
          'clinic_intake',
        );
        await expect(page.getByTestId('synthesis-tts-section')).toBeVisible({
          timeout: UI_READY,
        });
        await expect(
          page.getByTestId('synthesis-tts-policy-note'),
        ).toHaveText(TTS_POLICY_NOTE);

        await page.getByRole('combobox', { name: 'TTS provider' }).click();
        const ttsListbox = page.getByRole('listbox');
        await expect(ttsListbox.getByRole('option')).toHaveText(
          ALLOWED_TTS_LABELS,
        );
        await expect(
          ttsListbox.getByRole('option', { name: /eleven/i }),
        ).toHaveCount(0);
        await expect(
          ttsListbox.getByRole('option', { name: /openai/i }),
        ).toHaveCount(0);
        await ttsListbox
          .getByRole('option', { name: 'Vertex TTS', exact: true })
          .click();
        await expect(page.getByTestId('synthesis-tts-input')).toHaveValue(
          'vertex',
        );
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: Multimodal & Charts and Procedural Sim expose dynamic domains with no TTS selector',
      async () => {
        await selectModality('Multimodal & Charts');
        await expect(page.getByTestId('synthesis-domain-input')).toHaveValue(
          'charts',
        );
        await expect(page.getByTestId('synthesis-tts-section')).toHaveCount(0);
        await expect(page.getByTestId('synthesis-perturb-input')).toHaveCount(0);
        await page.getByRole('combobox', { name: 'Domain' }).click();
        const vqaListbox = page.getByRole('listbox');
        await expect(vqaListbox.getByRole('option')).toHaveText(
          MULTIMODAL_DOMAINS,
        );
        await vqaListbox.getByRole('option', { name: 'Charts', exact: true }).click();

        await selectModality('Procedural Sim');
        await expect(page.getByTestId('synthesis-domain-input')).toHaveValue(
          'portsim',
        );
        await expect(page.getByTestId('synthesis-tts-section')).toHaveCount(0);
        await page.getByRole('combobox', { name: 'Domain' }).click();
        const procListbox = page.getByRole('listbox');
        await expect(procListbox.getByRole('option')).toHaveText(
          PROCEDURAL_DOMAINS,
        );
        await procListbox
          .getByRole('option', { name: 'PortSim', exact: true })
          .click();
      },
      { timeout: UI_READY },
    );

    await test.step(
      'api & storage: invalid synthetic design requests fail validation with 400 and write 0 rows',
      async () => {
        const elevenRes = await actor.api.request<Record<string, unknown>>(
          'post',
          DESIGNS_API,
          {
            data: {
              name: rejectedElevenName,
              requirements: 'Clinic intake speech corpus',
              modality: 'speech_asr',
              synthesis: {
                domain: 'clinic_intake',
                count: 10,
                tts_backend: 'elevenlabs',
              },
              idempotency_key: `e2e-eleven-${suffix}`,
            },
          },
        );
        expect(elevenRes.status).toBe(400);
        expect(JSON.stringify(elevenRes.body)).toMatch(/ElevenLabs/i);

        const openAiRes = await actor.api.request<Record<string, unknown>>(
          'post',
          DESIGNS_API,
          {
            data: {
              name: rejectedOpenAiName,
              requirements: 'Clinic intake speech corpus',
              modality: 'speech_asr',
              synthesis: {
                domain: 'clinic_intake',
                count: 10,
                tts_backend: 'openai',
              },
              idempotency_key: `e2e-openai-${suffix}`,
            },
          },
        );
        expect(openAiRes.status).toBe(400);

        const nonSynthRes = await actor.api.request<Record<string, unknown>>(
          'post',
          DESIGNS_API,
          {
            data: {
              name: rejectedChatName,
              requirements: 'Chat support desk',
              modality: 'chat',
              synthesis: {
                domain: 'invoice',
                count: 10,
              },
              idempotency_key: `e2e-chat-${suffix}`,
            },
          },
        );
        expect(nonSynthRes.status).toBe(400);

        const overCountRes = await actor.api.request<Record<string, unknown>>(
          'post',
          DESIGNS_API,
          {
            data: {
              name: rejectedCountName,
              requirements: 'Invoice OCR',
              modality: 'ocr_document',
              synthesis: {
                domain: 'invoice',
                count: 2001,
              },
              idempotency_key: `e2e-count-${suffix}`,
            },
          },
        );
        expect(overCountRes.status).toBe(400);

        const rejectedRows = await probe.pg<{ cnt: string }>(
          `SELECT COUNT(*)::text AS cnt
             FROM ${JOBS_TABLE}
            WHERE organization_id = $1
              AND payload->'metadata'->>'name' = ANY($2::text[])`,
          [
            actor.organizationId,
            [
              rejectedElevenName,
              rejectedOpenAiName,
              rejectedChatName,
              rejectedCountName,
            ],
          ],
        );
        expect(rejectedRows[0]?.cnt).toBe('0');
      },
    );

    let createdJobId = '';

    await test.step(
      'ui & api: submitting OCR & Documents design sends synthesis payload and creates job',
      async () => {
        await selectModality('OCR & Documents');
        await page
          .getByLabel('Environment name (optional)', { exact: true })
          .fill(validName);
        await page.getByTestId('synthesis-count-input').fill('25');

        const createdPromise = page.waitForResponse(isDesignCreate, {
          timeout: UI_READY,
        });
        await page
          .getByRole('button', { name: 'Build environment', exact: true })
          .click();
        const response = await createdPromise;
        const sent = response.request().postDataJSON() as Record<string, unknown>;
        expect(sent).toMatchObject({
          name: validName,
          requirements: requirementsText,
          modality: 'ocr_document',
          synthesis: {
            domain: 'invoice',
            count: 25,
            difficulty: 'mixed',
            languages: ['en'],
            perturb_profile: 'clean',
          },
        });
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
      'storage: persisted design job stores synthetic modality and synthesis configuration',
      async () => {
        const rows = await probe.pg<StoredDesignRow>(
          `SELECT payload->'metadata'->'design'->>'modality' AS modality,
                  payload->'metadata'->'design'->'synthesis'->>'domain' AS domain,
                  payload->'metadata'->'design'->'synthesis'->>'count' AS count,
                  payload->'metadata'->'design'->'synthesis'->>'perturb_profile' AS perturb_profile
             FROM ${JOBS_TABLE}
            WHERE id = $1 AND organization_id = $2`,
          [createdJobId, actor.organizationId],
        );
        expect(rows).toEqual([
          {
            modality: 'ocr_document',
            domain: 'invoice',
            count: '25',
            perturb_profile: 'clean',
          },
        ]);
      },
    );
  },
);
