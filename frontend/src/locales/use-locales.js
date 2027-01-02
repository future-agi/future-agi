import { useCallback, useSyncExternalStore } from "react";
import { useTranslation } from "react-i18next";

import { localStorageGetItem } from "src/utils/storage-available";

import { useSettingsContext } from "src/components/settings";

import { allLangs, defaultLang, resolveSupportedLang } from "./config-lang";
import translationEn from "./langs/en.json";
import translationEs from "./langs/es.json";
import translationFr from "./langs/fr.json";
import translationPt from "./langs/pt.json";
import translationVi from "./langs/vi.json";
import translationCn from "./langs/cn.json";
import translationAr from "./langs/ar.json";

// ----------------------------------------------------------------------

export const AUTH_LANG_STORAGE_KEY = "authLocale";

export const AUTH_LOCALE_RESOURCES = {
  en: translationEn,
  es: translationEs,
  fr: translationFr,
  pt: translationPt,
  vi: translationVi,
  cn: translationCn,
  ar: translationAr,
};

let authLangCode = resolveSupportedLang(
  localStorageGetItem(AUTH_LANG_STORAGE_KEY, defaultLang.value),
).value;

const authListeners = new Set();

function subscribeAuthLang(listener) {
  authListeners.add(listener);
  return () => authListeners.delete(listener);
}

function getAuthLangSnapshot() {
  return authLangCode;
}

export function setAuthLangCode(newLang) {
  const resolved = resolveSupportedLang(newLang).value;
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      window.localStorage.setItem(AUTH_LANG_STORAGE_KEY, resolved);
    }
  } catch {
    // Ignore storage restrictions in private browsing or test sandboxes.
  }
  if (resolved !== authLangCode) {
    authLangCode = resolved;
    authListeners.forEach((listener) => listener());
  }
  return resolved;
}

function lookup(dict, key) {
  if (!dict || typeof key !== "string") return undefined;
  return key.split(".").reduce((acc, part) => {
    if (acc && typeof acc === "object" && Object.hasOwn(acc, part)) {
      return acc[part];
    }
    return undefined;
  }, dict);
}

export function translateAuthKey(langCode, key, options = {}) {
  const resolved = resolveSupportedLang(langCode).value;
  const value =
    lookup(AUTH_LOCALE_RESOURCES[resolved], key) ??
    lookup(AUTH_LOCALE_RESOURCES[defaultLang.value], key);
  if (typeof value === "string") return value;
  if (typeof options?.defaultValue === "string") return options.defaultValue;
  return key;
}

// ----------------------------------------------------------------------

export function useAuthLocales() {
  const langCode = useSyncExternalStore(
    subscribeAuthLang,
    getAuthLangSnapshot,
    getAuthLangSnapshot,
  );
  const currentLang = resolveSupportedLang(langCode);
  const dir = currentLang.value === "ar" ? "rtl" : "ltr";

  return {
    allLangs,
    currentLang,
    dir,
  };
}

export function useAuthTranslate() {
  const { currentLang, dir } = useAuthLocales();

  const t = useCallback(
    (key, options) => translateAuthKey(currentLang.value, key, options),
    [currentLang.value],
  );

  const onChangeLang = useCallback((newLang) => {
    return setAuthLangCode(newLang);
  }, []);

  return {
    t,
    ready: true,
    onChangeLang,
    currentLang,
    dir,
  };
}

// ----------------------------------------------------------------------

export function useLocales() {
  const langStorage = localStorageGetItem("i18nextLng");

  const currentLang =
    allLangs.find((lang) => lang.value === langStorage) || defaultLang;

  return {
    allLangs,
    currentLang,
  };
}

// ----------------------------------------------------------------------

export function useTranslate() {
  const { t, i18n, ready } = useTranslation();

  const settings = useSettingsContext();

  const onChangeLang = useCallback(
    (newlang) => {
      i18n.changeLanguage(newlang);
      settings.onChangeDirectionByLang(newlang);
    },
    [i18n, settings],
  );

  return {
    t,
    i18n,
    ready,
    onChangeLang,
  };
}
