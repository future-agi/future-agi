import { useCallback } from "react";
import { useTranslation } from "react-i18next";

import { localStorageGetItem } from "src/utils/storage-available";

import { useSettingsContext } from "src/components/settings";

import "./i18n";
import { allLangs, resolveSupportedLang } from "./config-lang";

// ----------------------------------------------------------------------

export function useLocales() {
  const { i18n } = useTranslation();
  const langStorage = localStorageGetItem("i18nextLng");

  const currentLang = resolveSupportedLang(
    i18n?.resolvedLanguage || i18n?.language || langStorage,
  );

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
      const resolved = resolveSupportedLang(newlang).value;
      try {
        window.localStorage.setItem("i18nextLng", resolved);
      } catch {
        // Ignore storage restrictions in private browsing or test sandboxes.
      }
      i18n.changeLanguage(resolved);
      settings?.onChangeDirectionByLang?.(resolved);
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
