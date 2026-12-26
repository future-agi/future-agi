import {
  es as esESAdapter,
  fr as frFRAdapter,
  ptBR as ptBRAdapter,
  vi as viVNAdapter,
  enUS as enUSAdapter,
  zhCN as zhCNAdapter,
  arSA as arSAAdapter,
} from "date-fns/locale";

// PLEASE REMOVE `LOCAL STORAGE` WHEN YOU CHANGE SETTINGS.
// ----------------------------------------------------------------------

export const allLangs = [
  {
    label: "English",
    value: "en",
    adapterLocale: enUSAdapter,
    icon: "flagpack:gb-nir",
  },
  {
    label: "Español",
    value: "es",
    adapterLocale: esESAdapter,
    icon: "solar:global-linear",
  },
  {
    label: "Français",
    value: "fr",
    adapterLocale: frFRAdapter,
    icon: "flagpack:fr",
  },
  {
    label: "Português",
    value: "pt",
    adapterLocale: ptBRAdapter,
    icon: "solar:global-linear",
  },
  {
    label: "中文",
    value: "cn",
    adapterLocale: zhCNAdapter,
    icon: "flagpack:cn",
  },
  {
    label: "العربية",
    value: "ar",
    adapterLocale: arSAAdapter,
    icon: "flagpack:sa",
  },
  {
    label: "Tiếng Việt",
    value: "vi",
    adapterLocale: viVNAdapter,
    icon: "flagpack:vn",
  },
];

export const defaultLang = allLangs[0]; // English

const LANG_ALIASES = {
  zh: "cn",
};

export function resolveSupportedLang(code) {
  if (!code || typeof code !== "string") return defaultLang;
  const normalized = code.trim().toLowerCase();
  const exact = allLangs.find((lang) => lang.value === normalized);
  if (exact) return exact;
  const base = normalized.split(/[-_]/)[0];
  const mapped = LANG_ALIASES[base] || base;
  return allLangs.find((lang) => lang.value === mapped) || defaultLang;
}

// GET MORE COUNTRY FLAGS
// https://icon-sets.iconify.design/flagpack/
// https://www.dropbox.com/sh/nec1vwswr9lqbh9/AAB9ufC8iccxvtWi3rzZvndLa?dl=0
