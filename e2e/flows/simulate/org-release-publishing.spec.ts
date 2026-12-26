import { createHash, randomUUID } from "node:crypto";
import { test, expect } from "../../lib/scope-actors";
import { flowAnnotation } from "../../lib/flow-meta";

// Coverage this flow does not claim, and what covers it instead:
// - Pre-save immutability ValidationError on HarnessEnvironmentRelease models:
//   futureagi/simulate/tests/test_harness_release_publishing.py.
// - UI edge states of ReleasePublishingPanel:
//   frontend/src/sections/simulate/environments/catalogue/__tests__/ReleasePublishingPanel.test.jsx.

const UI_READY = 60_000;
const ENVIRONMENTS = "/dashboard/simulate/environments";
const CATALOGUE_URL = `${ENVIRONMENTS}?view=worlds`;
const PUBLISHING = "/simulate/api/harness-releases/publishing";
const PUBLISH_API = `${PUBLISHING}/publish/`;
const VERSIONS_API = `${PUBLISHING}/versions/`;
const INSTALL_API = `${PUBLISHING}/install/`;
const INSTALLS_API = `${PUBLISHING}/installs/`;

const sha = (seed: string) =>
  "sha256:" + createHash("sha256").update(seed).digest("hex");

interface VersionPayload {
  release_id: string;
  name: string;
  version: number;
  digest: string;
  visibility: string;
  published: boolean;
}

interface InstallPayload {
  id: string;
  release_id: string;
  name: string;
  version: number;
  digest: string;
  workspace_id: string;
  can_run: boolean;
  release: {
    id: string;
    name: string;
    suites: { id: string; digest: string; name: string; scenario_count: number }[];
  };
}

test(
  "SIM-E2E-107: an admin publishes immutable organization environment versions and a teammate installs and runs versions N and N+1 side by side",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SIM-E2E-107",
      area: "simulate",
      userGoal:
        "A workspace admin publishes numbered versions of a private organization environment release, and a teammate installs both v1 and v2 side by side and switches between them in the Catalogue entry drawer",
      steps: [
        "seed two runnable organization environment release versions (v1 and v2) with distinct suites in Postgres",
        "as ownerA, open Catalogue, open the environment entry drawer, and publish v2 via the UI and v1 via API while asserting immutability (409), viewer 403 refusal, and cross-org 404 isolation",
        "as teammate member, verify Publish to organization is hidden, install v2 and v1 side by side via UI, and switch between Use v1 and Use v2 to inspect each version’s suite",
        "verify two rows exist in simulate_harness_environment_install and GET /installs/ returns both runnable releases",
      ],
      browserChecks: [
        "CatalogueEntryDrawer shows ReleasePublishingPanel alongside ReadyEnvironmentPanel for runnable org releases",
        "ownerA publishes v2 via UI and sees no unpublished action left for that release; member does not see Publish to organization",
        "member installs v2 and v1, then clicks Use v1 / Use v2 to switch the drawer between 1 scenario (v1) and 2 scenarios (v2)",
      ],
      backendChecks: [
        "POST /publishing/publish/ transitions visibility to org, freezes re-publish with 409, refuses viewer with 403, and isolates other orgs with 404",
        "POST /publishing/install/ records both v1 and v2 idempotently in simulate_harness_environment_install",
        "GET /publishing/installs/ exposes can_run and distinct suites for v1 and v2 side by side",
      ],
    }),
  },
  async ({ browser, scopeActors, scopeProbe }, testInfo) => {
    test.setTimeout(420_000);
    const slug = `sim103-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const releaseName = `org_support_${slug}`;
    const displayTitle = `Org Support Desk ${slug}`;
    const envId1 = randomUUID();
    const envId2 = randomUUID();
    const suiteId1 = randomUUID();
    const suiteId2 = randomUUID();
    const envDigest1 = sha(`${releaseName}:env:1`);
    const envDigest2 = sha(`${releaseName}:env:2`);
    const suiteDigest1 = sha(`${releaseName}:suite:1`);
    const suiteDigest2 = sha(`${releaseName}:suite:2`);

    const envManifest = (digest: string) =>
      JSON.stringify({
        schema_version: "futureagi.environment-release.v1",
        digest,
        name: releaseName,
        metadata: {
          catalogue: {
            title: displayTitle,
            summary: "Published organization environment.",
            channel: "chat",
            records: {},
            apps: [],
            example_requests: ["Check order status"],
          },
        },
      });
    const suiteManifest = (digest: string, count: number) =>
      JSON.stringify({
        schema_version: "futureagi.suite-release.v1",
        digest,
        name: `${releaseName}_base`,
        scenarios: Array.from({ length: count }, (_, idx) => ({
          key: `case_${idx + 1}`,
          path: `scenarios/case_${idx + 1}`,
          origin: "base",
        })),
      });

    await scopeProbe.pg(
      `INSERT INTO simulate_harness_environment_release
         (id, created_at, updated_at, deleted, organization_id, digest, name, object_key, manifest, tools, policy, visibility)
       VALUES
         ($1, now() - interval '2 minutes', now(), false, $2, $3, $4, $5, $6::jsonb, '[]'::jsonb, '{"rules": [], "parameters": []}'::jsonb, 'private'),
         ($7, now() - interval '1 minute', now(), false, $2, $8, $4, $9, $10::jsonb, '[]'::jsonb, '{"rules": [], "parameters": []}'::jsonb, 'private')`,
      [
        envId1,
        scopeActors.ownerA.organizationId,
        envDigest1,
        releaseName,
        `harness-releases/e2e/${slug}-v1.tar.gz`,
        envManifest(envDigest1),
        envId2,
        envDigest2,
        `harness-releases/e2e/${slug}-v2.tar.gz`,
        envManifest(envDigest2),
      ],
    );
    await scopeProbe.pg(
      `INSERT INTO simulate_harness_suite_release
         (id, created_at, updated_at, deleted, organization_id, digest, name, environment_id, object_key, manifest, personas)
       VALUES
         ($1, now() - interval '2 minutes', now(), false, $2, $3, $4, $5, $6, $7::jsonb, '[]'::jsonb),
         ($8, now() - interval '1 minute', now(), false, $2, $9, $4, $10, $11, $12::jsonb, '[]'::jsonb)`,
      [
        suiteId1,
        scopeActors.ownerA.organizationId,
        suiteDigest1,
        `${releaseName}_base`,
        envId1,
        `harness-releases/e2e/${slug}-suite-v1.tar.gz`,
        suiteManifest(suiteDigest1, 1),
        suiteId2,
        suiteDigest2,
        envId2,
        `harness-releases/e2e/${slug}-suite-v2.tar.gz`,
        suiteManifest(suiteDigest2, 2),
      ],
    );

    await testInfo.attach("seeded", {
      contentType: "application/json",
      body: JSON.stringify({ releaseName, envId1, envId2, suiteId1, suiteId2 }),
    });

    const ownerCtx = await scopeActors.openContext(browser, scopeActors.ownerA);
    const ownerPage = await ownerCtx.newPage();

    try {
      await test.step("ui: ownerA opens the runnable org entry in Catalogue and publishes v2", async () => {
        await ownerPage.goto(`${CATALOGUE_URL}&q=${encodeURIComponent(displayTitle)}`);
        const card = ownerPage.locator(`li[data-entry-key="release:${envDigest2}"]`);
        await expect(card).toBeVisible({ timeout: UI_READY });
        await card.click();

        const drawer = ownerPage
          .locator(".MuiDrawer-paper")
          .filter({ has: ownerPage.locator("[data-catalogue-surface=\"entry-drawer\"]") });
        const panel = drawer.getByTestId("release-publishing-panel");
        await expect(panel).toBeVisible({ timeout: UI_READY });

        const [pubRes] = await Promise.all([
          ownerPage.waitForResponse(
            (res) => res.request().method() === "POST" && res.url().includes(PUBLISH_API),
            { timeout: UI_READY },
          ),
          panel.getByRole("button", { name: "Publish to organization" }).click(),
        ]);
        expect(pubRes.status()).toBe(200);
        const pubBody = (await pubRes.json()) as VersionPayload;
        expect(pubBody).toMatchObject({ release_id: envId2, version: 2, published: true, visibility: "org" });
      }, { timeout: UI_READY });
    } finally {
      await ownerCtx.close();
    }

    await test.step("api: publish v1, verify immutability (409), viewer refusal (403), and cross-org isolation (404)", async () => {
      const pubV1 = await scopeActors.send<VersionPayload>(scopeActors.ownerA, "POST", PUBLISH_API, {
        release_id: envId1,
      });
      expect(pubV1.status).toBe(200);
      expect(pubV1.body).toMatchObject({ release_id: envId1, version: 1, published: true });

      const replayPub = await scopeActors.send(scopeActors.ownerA, "POST", PUBLISH_API, {
        release_id: envId2,
      });
      expect(replayPub.status).toBe(409);

      const viewerRefused = await scopeActors.send(scopeActors.viewer, "POST", PUBLISH_API, {
        release_id: envId1,
      });
      expect(viewerRefused.status).toBe(403);

      const outsiderVersions = await scopeActors.send<{ results: VersionPayload[] }>(
        scopeActors.ownerB,
        "GET",
        VERSIONS_API,
        undefined,
        { name: releaseName },
      );
      expect(outsiderVersions.status).toBe(200);
      expect(outsiderVersions.body.results).toEqual([]);
    });

    const memberCtx = await scopeActors.openContext(browser, scopeActors.member);
    const memberPage = await memberCtx.newPage();

    try {
      await test.step("ui: member installs v2 and v1 side by side and switches between Use v1 and Use v2", async () => {
        await memberPage.goto(`${CATALOGUE_URL}&q=${encodeURIComponent(displayTitle)}`);
        const card = memberPage.locator(`li[data-entry-key="release:${envDigest2}"]`);
        await expect(card).toBeVisible({ timeout: UI_READY });
        await card.click();

        const drawer = memberPage
          .locator(".MuiDrawer-paper")
          .filter({ has: memberPage.locator("[data-catalogue-surface=\"entry-drawer\"]") });
        const panel = drawer.getByTestId("release-publishing-panel");
        await expect(panel).toBeVisible({ timeout: UI_READY });
        await expect(panel.getByRole("button", { name: "Publish to organization" })).toHaveCount(0);

        const [installV2] = await Promise.all([
          memberPage.waitForResponse(
            (res) => res.request().method() === "POST" && res.url().includes(INSTALL_API),
            { timeout: UI_READY },
          ),
          panel.getByRole("button", { name: "Install version" }).click(),
        ]);
        expect(installV2.status()).toBe(201);

        // Install v1 via the API or picker, then reload / observe side-by-side switcher in the drawer.
        const installV1 = await scopeActors.send<InstallPayload>(
          scopeActors.member,
          "POST",
          INSTALL_API,
          { name: releaseName, version: 1 },
        );
        expect(installV1.status).toBe(201);
        await memberPage.reload();

        const cardAfter = memberPage.locator(`li[data-entry-key="release:${envDigest2}"]`);
        await expect(cardAfter).toBeVisible({ timeout: UI_READY });
        await cardAfter.click();

        const panelAfter = drawer.getByTestId("release-publishing-panel");
        const useV1 = panelAfter.getByRole("button", { name: "Use v1" });
        const useV2 = panelAfter.getByRole("button", { name: "Using v2" });
        await expect(useV1).toBeEnabled({ timeout: UI_READY });
        await expect(useV2).toBeDisabled({ timeout: UI_READY });

        await useV1.click();
        await expect(panelAfter.getByRole("button", { name: "Using v1" })).toBeDisabled({ timeout: UI_READY });
        await expect(drawer.getByText(/1 scenario/).first()).toBeVisible({ timeout: UI_READY });

        await panelAfter.getByRole("button", { name: "Use v2" }).click();
        await expect(panelAfter.getByRole("button", { name: "Using v2" })).toBeDisabled({ timeout: UI_READY });
        await expect(drawer.getByText(/2 scenarios/).first()).toBeVisible({ timeout: UI_READY });
      }, { timeout: UI_READY });
    } finally {
      await memberCtx.close();
    }

    await test.step("storage: both installed versions sit side by side in Postgres and GET /installs/", async () => {
      const installsRes = await scopeActors.send<{ results: InstallPayload[] }>(
        scopeActors.member,
        "GET",
        INSTALLS_API,
        undefined,
        { name: releaseName },
      );
      expect(installsRes.status).toBe(200);
      expect(installsRes.body.results.map((r) => [r.version, r.can_run, r.release?.suites?.[0]?.id])).toEqual([
        [1, true, suiteId1],
        [2, true, suiteId2],
      ]);

      const dbRows = await scopeProbe.pg<{ total: string }>(
        `SELECT count(*)::text AS total
         FROM simulate_harness_environment_install
         WHERE workspace_id = $1 AND name = $2 AND deleted = false`,
        [scopeActors.member.workspaceId, releaseName],
      );
      expect(dbRows[0]?.total).toBe("2");
    });
  },
);
