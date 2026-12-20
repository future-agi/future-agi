import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import LanguageDetector from "i18next-browser-languagedetector";

import { localStorageGetItem } from "src/utils/storage-available";

import { defaultLang, resolveSupportedLang } from "./config-lang";
import translationEn from "./langs/en.json";
import translationEs from "./langs/es.json";
import translationFr from "./langs/fr.json";
import translationPt from "./langs/pt.json";
import translationVi from "./langs/vi.json";
import translationCn from "./langs/cn.json";
import translationAr from "./langs/ar.json";

// ----------------------------------------------------------------------

const storedLng = localStorageGetItem("i18nextLng", defaultLang.value);
const lng = resolveSupportedLang(storedLng).value;

i18n
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources: {
      en: { translations: translationEn },
      es: { translations: translationEs },
      fr: { translations: translationFr },
      pt: { translations: translationPt },
      vi: { translations: translationVi },
      cn: { translations: translationCn },
      ar: { translations: translationAr },
    },
    lng,
    fallbackLng: defaultLang.value,
    debug: false,
    ns: ["translations"],
    defaultNS: "translations",
    interpolation: {
      escapeValue: false,
    },
  });

export default i18n;
