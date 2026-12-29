import { expect, test } from "../../lib/backend-request";
import { E2E } from "../../lib/env";
import { provisionActor } from "../../lib/provisioning";

const ROLE = "Backend / Platform Engineer / DevOps";
const GOAL = "Monitor LLMs and Agents";
const UI_READY = 60_000;

test.describe("Onboarding organization name reload recovery", () => {
  test("reloading /auth/jwt/setup-org after role/goals returns to org-name step and persists submitted name", async ({
    page,
    request,
  }) => {
    const unique = Date.now().toString(36);
    const submittedOrgName = `Acme Reload Org ${unique}`;
    const owner = await provisionActor(request, "org-reload");

    await page.goto(`${E2E.appUrl}/auth/jwt/login`);
    await page.getByLabel(/email/i).fill(owner.email);
    await page.getByLabel("Password", { exact: true }).fill(owner.password);
    await page.getByRole("button", { name: "Log in", exact: true }).click();
    await page.waitForURL(/setup-org/, { timeout: UI_READY });

    // Complete step 0 (role) and step 1 (goals) to reach step 2 (Organization Name).
    await page.getByText(ROLE, { exact: true }).click();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByText(GOAL, { exact: true }).click();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    const orgInput = page.getByLabel(/Organization Name/i);
    await expect(orgInput).toBeVisible({ timeout: UI_READY });

    // Reload bare /auth/jwt/setup-org and verify we return to step 2 instead of dashboard.
    await page.goto(`${E2E.appUrl}/auth/jwt/setup-org`);
    await expect(page).toHaveURL(/\/auth\/jwt\/setup-org/, { timeout: UI_READY });
    await expect(orgInput).toBeVisible({ timeout: UI_READY });
    await orgInput.fill(submittedOrgName);
    await page.getByRole("button", { name: "Continue", exact: true }).click();

    await page.waitForURL(/\/dashboard\//, { timeout: UI_READY });

    const token = await page.evaluate(() => localStorage.getItem("accessToken"));
    expect(token).toBeTruthy();
    const orgsResp = await request.get(`${E2E.apiUrl}/accounts/organizations/`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    expect(orgsResp.ok()).toBeTruthy();
    const orgsJson = await orgsResp.json();
    // accounts/serializers/contracts.py:OrganizationSelectionListResponseSerializer
    // returns { status: true, result: { organizations: [...], total_count } }.
    const orgs: Array<{ name?: string; display_name?: string }> =
      orgsJson?.result?.organizations ?? [];
    expect(Array.isArray(orgs)).toBe(true);
    const matched = orgs.find(
      (o) =>
        o.name === submittedOrgName && o.display_name === submittedOrgName,
    );
    expect(matched).toBeTruthy();
  });
});
