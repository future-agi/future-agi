import { expect, test } from "../../lib/backend-request";
import { E2E } from "../../lib/env";

const ROLE = "Backend / Platform Engineer / DevOps";
const GOAL = "Monitor LLMs and Agents";
const UI_READY = 60_000;

test.describe("Onboarding organization name reload recovery", () => {
  test("reloading /auth/jwt/setup-org after role/goals returns to org-name step and persists submitted name", async ({
    page,
    request,
  }) => {
    const unique = Date.now().toString(36);
    const email = `owner-${unique}@acme-${unique}.example`;
    const password = `LaunchPass!${unique}9`;
    const submittedOrgName = `Acme Reload Org ${unique}`;

    await page.goto(`${E2E.appUrl}/auth/jwt/register`);
    const fullName = page.getByLabel(/Full Name/i);
    const testFlight = page.getByText("Test flight", { exact: true });
    await expect(fullName.or(testFlight)).toBeVisible({ timeout: UI_READY });
    if (await testFlight.isVisible()) {
      await testFlight.click();
      await page.getByRole("button", { name: "Continue", exact: true }).click();
      const next = page.getByRole("button", { name: "Continue", exact: true });
      await expect(next).toBeEnabled({ timeout: UI_READY });
      await next.click();
    }
    const signUp = page.getByRole("link", { name: "Create an account", exact: true });
    await expect(fullName.or(signUp)).toBeVisible({ timeout: UI_READY });
    if (await signUp.isVisible()) await signUp.click();

    await fullName.fill("Reload Owner");
    await page.getByLabel("Email address", { exact: true }).fill(email);
    await page.getByLabel("Set password", { exact: true }).fill(password);
    await page.getByLabel("Confirm password", { exact: true }).fill(password);
    await page.getByRole("button", { name: "Create account", exact: true }).click();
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
    const orgs = orgsJson?.result || orgsJson?.results || [];
    const matched = orgs.find(
      (o: { name?: string; display_name?: string }) =>
        o.name === submittedOrgName && o.display_name === submittedOrgName,
    );
    expect(matched).toBeTruthy();
  });
});
