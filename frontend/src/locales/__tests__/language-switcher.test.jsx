import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { resolveSupportedLang } from "src/locales/config-lang";
import { useTranslate } from "src/locales/use-locales";
import i18n from "src/locales/i18n";
import AuthClassicLayout from "src/layouts/auth/classic";

const mockOnChangeDirectionByLang = vi.fn();

vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({
    onChangeDirectionByLang: mockOnChangeDirectionByLang,
  }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { pageView: "page-view" },
  getPageViewEvent: vi.fn(),
  pageViewPath: (path) => path,
  trackEvent: vi.fn(),
}));

function AuthLabelProbe() {
  const { t } = useTranslate();
  return (
    <div>
      <span data-testid="register-title">
        {t("auth.registerTitle", { defaultValue: "Create your account" })}
      </span>
      <span data-testid="login-subtitle">
        {t("auth.loginSubtitle", {
          defaultValue: "Welcome back. Log in to continue.",
        })}
      </span>
    </div>
  );
}

afterEach(async () => {
  cleanup();
  vi.clearAllMocks();
  window.localStorage.removeItem("i18nextLng");
  await i18n.changeLanguage("en");
});

describe("resolveSupportedLang", () => {
  it("resolves exact codes, browser locale tags, and unknown fallbacks", () => {
    expect(resolveSupportedLang("en").value).toBe("en");
    expect(resolveSupportedLang("es-MX").value).toBe("es");
    expect(resolveSupportedLang("pt-BR").value).toBe("pt");
    expect(resolveSupportedLang("zh-CN").value).toBe("cn");
    expect(resolveSupportedLang("ar-SA").value).toBe("ar");
    expect(resolveSupportedLang("fr-FR").value).toBe("fr");
    expect(resolveSupportedLang("xx-YY").value).toBe("en");
    expect(resolveSupportedLang(null).value).toBe("en");
  });
});

describe("LanguagePopover on auth surfaces", () => {
  it("switches language, updates auth translations, persists preference, and updates RTL", async () => {
    render(
      <MemoryRouter initialEntries={["/auth/jwt/register"]}>
        <AuthClassicLayout>
          <AuthLabelProbe />
        </AuthClassicLayout>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("register-title")).toHaveTextContent(
      "Create your account",
    );

    const trigger = screen.getByRole("button", { name: "Language" });
    fireEvent.click(trigger);

    fireEvent.click(screen.getByRole("menuitem", { name: "Español" }));
    expect(screen.getByTestId("register-title")).toHaveTextContent(
      "Crea tu cuenta",
    );
    expect(screen.getByTestId("login-subtitle")).toHaveTextContent(
      "Bienvenido de nuevo. Inicia sesión para continuar.",
    );
    expect(window.localStorage.getItem("i18nextLng")).toBe("es");
    expect(mockOnChangeDirectionByLang).toHaveBeenCalledWith("es");

    fireEvent.click(screen.getByRole("button", { name: "Idioma" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "العربية" }));
    expect(screen.getByTestId("register-title")).toHaveTextContent(
      "إنشاء حسابك",
    );
    expect(mockOnChangeDirectionByLang).toHaveBeenCalledWith("ar");
  });
});
