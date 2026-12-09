// The invitation sets a password, but this session does not use its JWTs.
// Sign in via the regular endpoint and read back the authenticated identity.
export async function signInSecondMember(
  api,
  { email, password, organizationId, workspaceId },
) {
  const tokens = await api.post("/accounts/token/", {
    email,
    password,
    remember_me: true,
  });
  if (
    typeof tokens?.access !== "string" ||
    !tokens.access ||
    typeof tokens?.refresh !== "string" ||
    !tokens.refresh
  ) {
    throw new Error("second Member login returned no token pair");
  }
  const memberApi = api.withAuth(tokens, organizationId, workspaceId);
  const info = await memberApi.get("/accounts/user-info/");
  if (
    !info?.id ||
    info.email !== email ||
    info.org_level !== 3 ||
    info.organization?.id !== organizationId ||
    info.default_workspace_id !== workspaceId ||
    info.ws_level !== 3
  ) {
    throw new Error(
      "second Member identity or workspace role does not match the invitation",
    );
  }
  return { tokens, api: memberApi };
}

export async function withSecondMemberSession(browser, provision, use) {
  const member = await provision();
  try {
    const context = await member.browser(browser);
    await use({ member, context, page: await context.newPage() });
  } finally {
    await member.dispose();
  }
}

export async function openMemberBrowserContext(
  browser,
  appUrl,
  installLogin,
  tokens,
  scope,
) {
  const origin = new URL(appUrl).origin;
  const context = await browser.newContext({ baseURL: appUrl });
  try {
    await context.addInitScript(installLogin, {
      access: tokens.access,
      refresh: tokens.refresh,
      ...scope,
      origin,
    });
    // WorkspaceContext rejects a stored workspace without its org marker.
    await context.addInitScript(
      ({ origin, organizationId }) => {
        if (location.origin === origin)
          sessionStorage.setItem("workspaceOrgId", organizationId);
      },
      { origin, organizationId: scope.organizationId },
    );
    return context;
  } catch (error) {
    await context.close();
    throw error;
  }
}
