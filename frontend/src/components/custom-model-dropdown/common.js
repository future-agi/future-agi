import { localProviderLogo } from "src/utils/localProviderLogo";
import { getModelEligibility } from "src/sections/develop-detail/Common/modelAccess";

export const LOGO_WITH_BLACK_BACKGROUND = [
  "openai",
  "cerebras",
  "ollama",
  "xai",
];

// Raw img callers use the resolved local asset for dark-mode inversion.
export const isBlackBackgroundLogo = (logoUrl) =>
  logoUrl === "/icons/settings/openai.png" ||
  logoUrl === "/assets/icons/apps/vendor-xai.svg" ||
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

// model_detail objects exist in two shapes: the backend contract is snake_case
// (models_list, prompt template snapshots) while dropdown-picked values carry
// camelCase aliases. Fill both so every reader resolves regardless of source.
export const normalizeModelOption = (option) => {
  if (!option || option?.value === "no") return option;
  const modelName =
    option.modelName ?? option.model_name ?? option.name ?? option.value ?? "";
  const type = option.type ?? option.mode ?? option.model_type;
  const supportsReasoning =
    option.supports_reasoning ?? option.supportsReasoning;
  const reasoningLevels = option.reasoning_levels ?? option.reasoningLevels;
  return {
    ...option,
    modelName,
    model_name: option.model_name ?? modelName,
    providers: option.providers ?? option.provider ?? "",
    isAvailable: option.isAvailable ?? option.is_available ?? false,
    is_available: option.is_available ?? option.isAvailable ?? false,
    logoUrl: localProviderLogo(option),
    logo_url: localProviderLogo(option),
    // Never fabricate `type`: the backend's modality filter treats a MISSING
    // model_detail.type as "chat", but an empty string matches nothing —
    // stamping "" here would drop resaved prompts from modality tabs.
    ...(type !== undefined && { type }),
    ...(supportsReasoning !== undefined && {
      supports_reasoning: supportsReasoning,
      supportsReasoning,
    }),
    ...(Array.isArray(reasoningLevels) && {
      reasoning_levels: reasoningLevels,
      reasoningLevels,
    }),
  };
};

// Shared-picker eligibility of one normalized option. Rows that carry the
// managed-or-BYOK contract follow the adapter; BYOK and pre-contract rows keep
// the picker's original gate, which read `option.isAvailable` and nothing else.
export const pickerEligibility = (option) =>
  getModelEligibility(option, option?.isAvailable);
