// What cloud billing answers about automatic reload. The Billing page has two
// forms for the same reload, so both read this one answer: the card a reload
// charges, and the card and daily limits the next save would agree to.

import { useQuery } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { formatAmount } from "./gateway-credits/format";
import { getBillingV2Endpoint } from "./retentionConstants";

export const RELOAD_SETTINGS_KEY = ["v2-auto-reload"];
export const reloadSettingsEndpoint = () => getBillingV2Endpoint("autoReload");

export function useReloadSettings({ enabled = true } = {}) {
  return useQuery({
    queryKey: RELOAD_SETTINGS_KEY,
    queryFn: () => axios.get(reloadSettingsEndpoint()),
    select: (res) => res?.data?.result ?? null,
    enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

/** "At most 3 reloads and $75.00 a day.", or "" while either is unknown. */
export function dailyLimitText(count, amountUsd) {
  if (!count || amountUsd == null) return "";
  return `At most ${count} ${count === 1 ? "reload" : "reloads"} and ${formatAmount(amountUsd)} a day.`;
}

/** The daily limits that the next save stores for `amount`, in words. */
export function nextLimitText(settings, amount) {
  return dailyLimitText(
    settings.next_daily_count_cap,
    nextAmountLimit(settings, amount),
  );
}

// In whole cents: 40.1 * 3 is 120.30000000000001.
const nextAmountLimit = (settings, amount) =>
  settings.next_daily_amount_cap_usd ??
  (Math.round(Number(amount) * 100) * settings.next_daily_count_cap) / 100;

/** The kept answer after a save of the other form (`saved`: what it sent). */
export function withSavedReload(kept, saved) {
  const before = kept?.data?.result;
  if (!before || !saved) return kept;
  const result = {
    ...before,
    enabled: saved.enabled,
    last_failure_reason: null,
    idle_reason: null,
    reload_payment_method: null,
  };
  if (saved.enabled) {
    Object.assign(result, {
      threshold_usd: saved.threshold_usd,
      amount_usd: saved.amount_usd,
      reload_payment_method: nextCard(before),
      daily_count_cap: before.next_daily_count_cap,
      daily_amount_cap_usd: nextAmountLimit(before, saved.amount_usd),
    });
  }
  return { ...kept, data: { ...kept.data, result } };
}

/** Nobody could say which cards are saved: not the same as no saved card. */
export const cardsUnread = (settings) =>
  settings?.payment_method_unread === true;

/** The next due reload finds no card and turns itself off. */
export const chargedCardGone = (settings) =>
  settings?.enabled === false &&
  settings.last_failure_reason === "payment_method_removed";

/**
 * A reload from before the settings of the gateway credits is on: these settings
 * (`savedOn`) say off, and it was agreed to for no card that they name.
 */
export const earlierReloadOn = (settings, savedOn) =>
  !savedOn && settings?.enabled === true && !settings.reload_payment_method;

/** The two answers differ, and neither a removed card nor an earlier reload explains it. */
export const answersDiffer = (settings, savedOn) =>
  !!settings &&
  !!settings.enabled !== savedOn &&
  !chargedCardGone(settings) &&
  !earlierReloadOn(settings, savedOn);

/** The card the next save agrees to: {id, last4?}, or null without a card. */
export function nextCard(settings) {
  if (!settings) return null;
  if (settings.next_payment_method) return settings.next_payment_method;
  const id = settings.default_payment_method_id;
  return id ? { id } : null;
}
