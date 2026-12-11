export const LOGO_WITH_BLACK_BACKGROUND = ["openai", "cerebras", "ollama"];

// `<Image>` call sites gate the dark-mode invert on the model's `providers`
// field, but raw `<img>` sites don't always have one (simulator agent rows
// carry only the URL). Each allowlisted provider owns exactly one filename in
// ProviderLogoUrls, so the URL answers the same question.
export const isBlackBackgroundLogo = (logoUrl) =>
  logoUrl === "/icons/settings/openai.png" ||
  (typeof logoUrl === "string" &&
    logoUrl.includes("provider-logos") &&
    LOGO_WITH_BLACK_BACKGROUND.some((provider) =>
      logoUrl.toLowerCase().includes(provider),
    ));

// A provider mark drawn in black reads light on a dark surface.
export const providerMarkSx = (theme, logoUrl) =>
  theme?.palette?.mode === "dark" && isBlackBackgroundLogo(logoUrl)
    ? { filter: "invert(1) brightness(2)" }
    : {};

const KNOWN_CREDENTIAL_MODES = new Set(["managed", "byok", "unavailable"]);
const PAYER_FOR_MODE = Object.freeze({
  managed: "future_agi_credits",
  byok: "own_provider_key",
});
const PAYER_LABELS = Object.freeze({
  future_agi_credits: "Future AGI credits",
  own_provider_key: "Your provider key",
});

// Shared-picker eligibility of one normalized option. Rows that carry the
// managed-or-BYOK contract follow it; BYOK and pre-contract rows keep the
// picker's original gate (`option.isAvailable`).
export const pickerEligibility = (option) => {
  const rawMode = option?.credential_mode ?? option?.credentialMode;
  const mode = KNOWN_CREDENTIAL_MODES.has(rawMode) ? rawMode : null;
  const contract =
    Object.hasOwn(option ?? {}, "credential_mode") ||
    Object.hasOwn(option ?? {}, "credentialMode");
  const available = option?.is_available ?? option?.isAvailable;
  let selectable;
  if (mode === "managed") {
    selectable = available !== false;
  } else if (mode === "unavailable" || (contract && mode === null)) {
    selectable = false;
  } else {
    selectable = Boolean(option?.isAvailable);
  }
  const reportedPayer =
    option?.payer && Object.hasOwn(PAYER_LABELS, option.payer)
      ? option.payer
      : null;
  const payer =
    selectable && mode && PAYER_FOR_MODE[mode] === reportedPayer
      ? reportedPayer
      : null;
  return {
    mode,
    selectable,
    needsProviderSetup:
      !selectable &&
      mode !== "managed" &&
      (!contract || mode === "byok" || mode === "unavailable"),
    payer,
    payerLabel: payer ? PAYER_LABELS[payer] : null,
  };
};

// model_detail objects exist in two shapes: the backend contract is snake_case
// (models_list, prompt template snapshots) while dropdown-picked values carry
// camelCase aliases. Fill both so every reader resolves regardless of source.
export const normalizeModelOption = (option) => {
  if (!option || option?.value === "no") return option;
  const modelName =
    option.modelName ?? option.model_name ?? option.name ?? option.value ?? "";
  const type = option.type ?? option.mode ?? option.model_type;
  return {
    ...option,
    modelName,
    model_name: option.model_name ?? modelName,
    providers: option.providers ?? option.provider ?? "",
    isAvailable: option.isAvailable ?? option.is_available ?? false,
    is_available: option.is_available ?? option.isAvailable ?? false,
    logoUrl: option.logoUrl ?? option.logo_url ?? "",
    logo_url: option.logo_url ?? option.logoUrl ?? "",
    // Never fabricate `type`: the backend's modality filter treats a MISSING
    // model_detail.type as "chat", but an empty string matches nothing —
    // stamping "" here would drop resaved prompts from modality tabs.
    ...(type !== undefined && { type }),
  };
};
