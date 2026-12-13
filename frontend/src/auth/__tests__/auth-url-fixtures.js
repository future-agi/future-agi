/* eslint-env node */
import fs from "node:fs";
import path from "node:path";

export const indexHtml = fs.readFileSync(
  path.resolve(__dirname, "../../../index.html"),
  "utf8",
);
export const parsedIndex = new DOMParser().parseFromString(
  indexHtml,
  "text/html",
);
export const intake = parsedIndex.querySelector(
  "script[data-omega-connect-intake]",
);
export const handoffIntake = parsedIndex.querySelector(
  "script#auth-handoff-intake",
);
export const stashKey = "__faiAuthRedirect";
export const onboardingStorageKey = "fai.auth.onboarding.v1";
export const visit = (url) =>
  window.history.replaceState({ marker: "kept" }, "", url);

export function runIntake() {
  // Execute only the real, first inline script, never the analytics scripts.
  // eslint-disable-next-line no-new-func
  new Function(intake.textContent)();
}

export function runHandoffIntake() {
  // Run only the real sign-in handoff intake, never the analytics scripts.
  // eslint-disable-next-line no-new-func
  new Function(handoffIntake.textContent)();
}

export function resetIntake() {
  window.sessionStorage.clear();
  delete window[stashKey];
  delete window.__omegaConnect;
  delete window.__authHandoff;
  delete window.__authHandoffScrubFailed;
  visit("/");
}

// A one-time handoff code has the server's shape: 43 URL-safe characters.
export const handoffCode = (letter) => letter.repeat(43);

// [flow, landing path, what the landing address carries]. Google, GitHub,
// Microsoft and SAML sign-in land with a fragment handoff and never a token;
// the marketplace and support flows keep their own query parameters.
export const flows = [
  [
    "Google",
    "/dashboard/develop",
    `#handoff=${handoffCode("g")}&kind=sso&next=%2Fdashboard%2Fruns&is_new_user=true`,
  ],
  [
    "GitHub",
    "/dashboard/develop",
    `#handoff=${handoffCode("h")}&kind=sso&is_new_user=false`,
  ],
  [
    "Microsoft",
    "/dashboard/develop",
    `#handoff=${handoffCode("m")}&kind=sso&is_new_user=true`,
  ],
  [
    "SAML",
    "/dashboard/develop",
    `#handoff=${handoffCode("s")}&kind=saml&next=%2Fdashboard%2Fruns&auth=saml`,
  ],
  [
    "AWS launch",
    "/dashboard/develop",
    "?access_token=fake-aws&refresh_token=fake-aws-refresh&new_org=true",
  ],
  ["AWS signup", "/auth/jwt/register", "?onboarding_token=fake-aws-onboarding"],
  [
    "GCP signup",
    "/auth/jwt/register",
    "?onboarding_gcp_token=fake-gcp-onboarding",
  ],
  ["SOS", "/sos", "?access=fake-sos&refresh=fake-sos-refresh"],
];
