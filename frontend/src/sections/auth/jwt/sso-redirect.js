// The SSO initiation endpoint returns the IdP redirect URL under result.url.
export function getSsoRedirectUrl(data) {
  return data?.result?.url || null;
}

// The host of a sign-in redirect URL, for debug logs. The query string carries
// the sign-in's state (and nonce), so only the host is ever logged.
export function redirectHostForLog(url) {
  if (!url) return null;
  try {
    return new URL(url).host;
  } catch {
    return "unparseable";
  }
}
