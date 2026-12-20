import { useCallback, useSyncExternalStore } from "react";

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

const RESOURCES = {
  en: translationEn,
  es: translationEs,
  fr: translationFr,
  pt: translationPt,
  vi: translationVi,
  cn: translationCn,
  ar: translationAr,
};

let currentLangCode = resolveSupportedLang(
  localStorageGetItem("i18nextLng", defaultLang.value),
).value;

const listeners = new Set();

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function getSnapshot() {
  return currentLangCode;
}

export function setCurrentLangCode(newLang) {
  const resolved = resolveSupportedLang(newLang).value;
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      window.localStorage.setItem("i18nextLng", resolved);
    }
  } catch {
    // Ignore storage restrictions in private browsing or test sandboxes.
  }
  if (resolved !== currentLangCode) {
    currentLangCode = resolved;
    listeners.forEach((listener) => listener());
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

export function translateKey(langCode, key, options = {}) {
  const resolved = resolveSupportedLang(langCode).value;
  const value =
    lookup(RESOURCES[resolved], key) ?? lookup(RESOURCES[defaultLang.value], key);
  if (typeof value === "string") return value;
  if (typeof options?.defaultValue === "string") return options.defaultValue;
  return key;
}

// ----------------------------------------------------------------------

export function useLocales() {
  const langCode = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const currentLang = resolveSupportedLang(langCode);

  return {
    allLangs,
    currentLang,
  };
}

// ----------------------------------------------------------------------

export function useTranslate() {
  const langCode = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const settings = useSettingsContext();

  const t = useCallback(
    (key, options) => translateKey(langCode, key, options),
    [langCode],
  );

  const onChangeLang = useCallback(
    (newlang) => {
      const resolved = setCurrentLangCode(newlang);
      settings?.onChangeDirectionByLang?.(resolved);
    },
    [settings],
  );

  return {
    t,
    ready: true,
    onChangeLang,
  };
}
