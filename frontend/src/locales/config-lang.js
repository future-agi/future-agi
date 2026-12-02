import {
  fr as frFRAdapter,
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
    label: "French",
    value: "fr",
    adapterLocale: frFRAdapter,
    icon: "flagpack:fr",
  },
  {
    label: "Vietnamese",
    value: "vi",
    adapterLocale: viVNAdapter,
    icon: "flagpack:vn",
  },
  {
    label: "Chinese",
    value: "cn",
    adapterLocale: zhCNAdapter,
    icon: "flagpack:cn",
  },
  {
    label: "Arabic",
    value: "ar",
    adapterLocale: arSAAdapter,
    icon: "flagpack:sa",
  },
];

export const defaultLang = allLangs[0]; // English

// GET MORE COUNTRY FLAGS
// https://icon-sets.iconify.design/flagpack/
// https://www.dropbox.com/sh/nec1vwswr9lqbh9/AAB9ufC8iccxvtWi3rzZvndLa?dl=0
