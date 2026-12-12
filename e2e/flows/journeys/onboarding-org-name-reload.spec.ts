import { expect, test } from "@playwright/test";

const BASE_URL = process.env.E2E_BASE_URL || "http://127.0.0.1:3000";
const API_URL = process.env.E2E_API_URL || "http://127.0.0.1:8000";

test.describe("Onboarding organization name reload recovery", () => {
  test("reloading /auth/jwt/setup-org after role/goals returns to org-name step and persists submitted name", async ({
    page,
    request,
  }) => {
    const unique = Date.now().toString(36);
    const email = `owner-${unique}@acme-${unique}.example`;
    const password = `LaunchPass!${unique}9`;
    const submittedOrgName = `Acme Reload Org ${unique}`;

    await page.goto(`${BASE_URL}/auth/jwt/register`);
    await page.getByLabel(/email/i).fill(email);
    await page.getByLabel(/password/i).first().fill(password);
    const nameInput = page.getByLabel(/name/i).first();
    if (await nameInput.isVisible()) {
      await nameInput.fill("Reload Owner");
    }
    await page.getByRole("button", { name: /sign up|register|create/i }).click();
    await page.waitForURL(/setup-org/);

    // Complete step 0 (role) and step 1 (goals) to reach step 2 (Organization Name).
    const firstRole = page.getByRole("button").first();
    await firstRole.click();
    await page.getByRole("button", { name: /continue/i }).click();
    await page.getByRole("button").first().click();
    await page.getByRole("button", { name: /continue/i }).click();
    await expect(page).toHaveURL(/setup-org.*step=2/);

    // Reload bare /auth/jwt/setup-org and verify we return to step 2 instead of dashboard.
    await page.goto(`${BASE_URL}/auth/jwt/setup-org`);
    await expect(page).toHaveURL(/setup-org.*step=2/);

    const orgInput = page.getByPlaceholder(/organization|company/i);
    await expect(orgInput).toBeVisible();
    await orgInput.fill(submittedOrgName);
    await page.getByRole("button", { name: /continue|finish|get started/i }).click();

    await page.waitForURL(/dashboard/);

    const token = await page.evaluate(() => localStorage.getItem("accessToken"));
    expect(token).toBeTruthy();
    const orgsResp = await request.get(`${API_URL}/accounts/organizations/`, {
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
