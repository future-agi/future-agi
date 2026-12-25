import { describe, expect, it } from "vitest";

import {
  agreementStands,
  reloadHeldUp,
  reloadReasonText,
} from "../reloadReason";

const text = (reason, enabled, canTurnOn = true) =>
  reloadReasonText(reason, { enabled, canTurnOn });

describe("why automatic reload is off or adds nothing", () => {
  it("keeps the agreement only where nothing is missing from it", () => {
    expect(agreementStands(null)).toBe(true);
    expect(agreementStands("daily_limit_reached")).toBe(true);
    expect(agreementStands("consent_missing")).toBe(false);
    expect(agreementStands("receivable_open")).toBe(false);
  });

  it.each([
    ["marketplace_billed", true],
    ["receivable_open", true],
    ["dispute_open", true],
    ["reload_unsettled", true],
    ["no_billing_customer", true],
    ["daily_limit_reached", true],
    ["card_declined", true],
    ["consent_missing", false],
    ["consent_actor_not_admin", false],
    ["daily_caps_required", false],
    ["amount_not_priced", false],
    [null, false],
  ])("%s is held up by something else than a save: %s", (reason, heldUp) => {
    expect(reloadHeldUp(reason)).toBe(heldUp);
  });

  it.each([
    ["payment_method_removed", /card it charged was removed.*default card/],
    ["authentication_required", /bank asked to confirm/],
    ["settings_changed", /did not finish/],
    ["stale_claim_cleared", /did not finish/],
    ["payment_intent_canceled", /did not finish/],
    ["stripe_refused_InvalidRequestError", /did not go through.*Check your/],
    ["payment_intent_requires_payment_method", /did not go through.*Check your/],
    ["payment_intent_requires_action", /bank asked to confirm/],
    ["incorrect_cvc", /card was declined/],
    ["some_new_code", /did not go through.*Check your/],
    ["card_declined", /card was declined/],
    ["expired_card", /card was declined/],
  ])("%s turned it off", (reason, words) => {
    expect(text(reason, false)).toMatch(words);
    expect(text(reason, false)).toMatch(
      /^Automatic reload was turned off because /,
    );
  });

  it.each([
    ["daily_caps_required", /no daily limit yet.*Accept/],
    ["consent_actor_not_admin", /no longer an owner or admin.*Accept/],
    ["auto_reload_consent_required", /needs your agreement again.*Accept/],
    ["consent_missing", /needs your agreement again.*Accept/],
    ["amount_not_priced", /amount is no longer offered.*Choose another/],
    ["receivable_open", /payment is still open/],
    ["dispute_open", /payment is still open/],
    ["no_billing_customer", /billing account could not be found.*Contact/],
    ["some_new_code", /something holds it up right now.*contact support/],
    ["daily_amount_cap_below_reload", /lower than one reload.*smaller amount/],
    ["marketplace_billed", /through a cloud marketplace.*turn it off/],
    ["card_declined", /card was declined\. Choose another default card/],
    ["reload_unsettled", /earlier reload has no result yet.*Contact support/],
    [
      "daily_limit_reached",
      /limit for today is used.*after midnight UTC.*add them yourself\.$/,
    ],
  ])("%s keeps it from adding credits while it is on", (reason, words) => {
    expect(text(reason, true)).toMatch(words);
    expect(text(reason, true)).toMatch(
      /^Automatic reload is on but adds nothing because /,
    );
  });

  it("asks for a default card where none is left", () => {
    const words = reloadReasonText("payment_method_removed", {
      enabled: false,
      canTurnOn: true,
      hasCard: false,
    });
    expect(words).toMatch(
      /was removed\. Choose a default card or add one, then turn it on again\.$/,
    );
  });

  it("names the card first where an agreement needs one", () => {
    const idle = (reason) =>
      reloadReasonText(reason, {
        enabled: true,
        canTurnOn: true,
        hasCard: false,
      });
    expect(idle("auto_reload_consent_required")).toMatch(
      /again\. Choose a default card or add one first\. Accept the authorization below and save\.$/,
    );
    expect(idle("reload_unsettled")).not.toMatch(/default card/);
  });

  it("never shows a code, and gives no advice that cannot be followed", () => {
    for (const enabled of [true, false]) {
      expect(text("some_new_code", enabled)).not.toContain("some_new_code");
      expect(text("some_new_code", enabled, false).split(". ")).toHaveLength(1);
    }
  });

  it("says nothing without a reason", () => {
    expect(text("", true)).toBe("");
    expect(text(undefined, false)).toBe("");
  });
});
