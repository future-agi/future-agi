import { describe, expect, it } from "vitest";

import { signInResult, startFailureText } from "../signin-result";

// A vendor that forgot the client we registered, or the organization's own
// app: the console says it in plain words and never repeats the vendor's text.

const VENDOR = "invalid_request: client_id must be a registered client";

describe("a sign-in the vendor refused for its client", () => {
  it("lands on the callback's reason in plain words, as a warning", () => {
    const result = signInResult("client_refused", "Slate Docs");
    expect(result.variant).toBe("warning");
    expect(result.message).toBe(
      "Slate Docs is not connected. It did not recognise the OAuth app this sign-in used; start it again, or ask an admin to check the app in OAuth app setup.",
    );
  });

  it("does not fall back to the generic did-not-finish line", () => {
    expect(signInResult("client_refused", "Slate Docs").message).not.toMatch(
      /did not finish/,
    );
  });
});

describe("a sign-in that could not start", () => {
  it("says the vendor is not accepting sign-in, without the vendor's words", () => {
    const text = startFailureText(
      { code: "oauth_client_refused", message: VENDOR },
      "Slate Docs",
    );
    expect(text).toBe(
      "Slate Docs is not accepting this sign-in right now. Try again in a few minutes; if it keeps happening, ask an admin to check Slate Docs in OAuth app setup.",
    );
    expect(text).not.toContain("client_id");
  });

  it("tells a member the organization's own OAuth app is not recognised", () => {
    const text = startFailureText(
      { code: "org_oauth_app_refused", message: VENDOR },
      "Slate Docs",
    );
    expect(text).toBe(
      "Slate Docs no longer recognises your organization's OAuth app. Check its client ID and secret in OAuth app setup.",
    );
    expect(text).not.toContain("client_id");
  });

  it("asks for an admin to set the sign-in up again when the registration host changed", () => {
    expect(
      startFailureText(
        { code: "registration_host_changed", message: "x" },
        "Slate Docs",
      ),
    ).toBe("Ask an admin to set up Slate Docs sign-in again");
  });

  it.each([
    [
      "another_vendors_sign_in",
      "Slate Docs sends people to another vendor to sign in. Ask an admin to set up your organization's own OAuth app for it.",
    ],
    [
      "app_registration_off",
      "This deployment no longer lets vendors register Future AGI by themselves. Ask an admin to set up your organization's own OAuth app for Slate Docs.",
    ],
    [
      "callback_needs_https",
      "Nobody can sign in to Slate Docs until this deployment has an https address. Ask whoever runs it.",
    ],
    [
      "redirect_not_accepted",
      "Slate Docs doesn't send people back to this deployment's address, so a sign-in can't finish. Ask whoever runs this deployment to give it a public https address.",
    ],
    [
      "oauth_client_unavailable",
      "Slate Docs doesn't accept Future AGI's own app. Ask an admin to set up your organization's own OAuth app.",
    ],
    [
      "vendor_busy",
      "Slate Docs isn't answering right now. Try again in a few minutes.",
    ],
  ])(
    "says what stands in the way of a sign-in refused with %s",
    (code, words) => {
      for (const typedOnly of [false, true])
        expect(
          startFailureText({ code, message: VENDOR }, "Slate Docs", {
            typedOnly,
          }),
        ).toBe(words);
    },
  );

  it("keeps the API's own words for any other refusal, else a plain line", () => {
    expect(
      startFailureText(
        { code: "not_admin", message: "Ask an admin." },
        "Slate",
      ),
    ).toBe("Ask an admin.");
    expect(startFailureText({ code: "", message: "" }, "Slate")).toBe(
      "Sign-in could not start.",
    );
  });
});

it("uses the stale-client branch only on its typed refusal", () => {
  expect(
    startFailureText({ message: VENDOR }, "Slate Docs", { typedOnly: true }),
  ).toBe("Sign-in couldn't start. Try again.");
  expect(
    startFailureText(
      { code: "org_oauth_app_refused", message: VENDOR },
      "Slate Docs",
      { typedOnly: true },
    ),
  ).toMatch(/OAuth app setup/);
});
