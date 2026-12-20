/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { allLangs, resolveSupportedLang } from "src/locales/config-lang";
import {
  AUTH_LANG_STORAGE_KEY,
  AUTH_LOCALE_RESOURCES,
  setAuthLangCode,
  useLocales,
} from "src/locales/use-locales";
import JwtLoginView from "src/sections/auth/jwt/jwt-login-view";
import JwtRegisterView from "src/sections/auth/jwt/jwt-register-view";

const mocks = vi.hoisted(() => ({
  mode: {
    isOSS: false,
    isCloud: true,
    isSuccess: true,
    accountExists: false,
    publicSignupOpen: true,
    oauthProviders: { google: true, github: true },
  },
}));

vi.mock("src/routes/hooks", async () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useParams: (await import("react-router-dom")).useParams,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    login: vi.fn(),
    register: vi.fn(),
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    auth: {
      login: "/login",
      service: () => "",
      gcpSignUp: "",
      awsSignUp: "",
    },
    passkey: {
      authenticateOptions: "/options",
      authenticateVerify: "/verify",
    },
    invite: { accept_invitation: () => "/invite" },
  },
}));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn().mockResolvedValue("token"),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { info: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mocks.mode,
  usePostLoginPath: () => "/dashboard/get-started",
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => true,
  startAuthentication: vi.fn(),
}));
vi.mock("src/components/RegionSelect", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/auth/signal/use-signal-canvas", () => ({
  default: () => ({ current: null }),
}));
vi.mock("src/sections/auth/jwt/password-sent-view", () => ({
  default: () => null,
}));

function renderAuthRoute(path, element) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path={path} element={element} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.mode = {
    isOSS: false,
    isCloud: true,
    isSuccess: true,
    accountExists: false,
    publicSignupOpen: true,
    oauthProviders: { google: true, github: true },
  };
  setAuthLangCode("en");
  window.localStorage.removeItem(AUTH_LANG_STORAGE_KEY);
  window.localStorage.removeItem("i18nextLng");
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  setAuthLangCode("en");
  window.localStorage.removeItem(AUTH_LANG_STORAGE_KEY);
  window.localStorage.removeItem("i18nextLng");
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

describe("auth locale key parity", () => {
  it("keeps identical non-empty auth.* keys across all 7 locales", () => {
    const enAuth = AUTH_LOCALE_RESOURCES.en?.auth;
    expect(enAuth).toBeTruthy();
    const expectedKeys = Object.keys(enAuth).sort();
    expect(expectedKeys.length).toBeGreaterThan(0);

    for (const lang of allLangs) {
      const resource = AUTH_LOCALE_RESOURCES[lang.value];
      expect(resource?.auth, `missing auth block for ${lang.value}`).toBeTruthy();
      expect(Object.keys(resource.auth).sort()).toEqual(expectedKeys);
      for (const key of expectedKeys) {
        expect(
          typeof resource.auth[key] === "string" &&
            resource.auth[key].trim().length > 0,
          `empty auth.${key} for ${lang.value}`,
        ).toBe(true);
      }
    }
  });
});

describe("LanguagePopover on real auth views", () => {
  it("renders in the login top nav, translates JwtLoginView to es and ar, and keeps RTL/locale scoped to auth", () => {
    const { container } = renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    const sgRoot = container.querySelector(".sg");
    expect(sgRoot).toHaveAttribute("dir", "ltr");

    const trigger = screen.getByRole("button", { name: "Language" });
    expect(trigger.closest(".sg-top-right")).not.toBeNull();
    expect(screen.getByRole("heading", { name: "Log in to Future AGI" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with Google" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Sign in with Passkey" }),
    ).toBeInTheDocument();

    // Switch to Spanish
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Español" }));

    expect(
      screen.getByRole("heading", { name: "Inicia sesión en Future AGI" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Bienvenido de nuevo. Inicia sesión para continuar."),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Correo electrónico")).toBeInTheDocument();
    expect(screen.getByLabelText("Contraseña")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Recuérdame" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Iniciar sesión" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/¿Nuevo en Future AGI\?/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Crear una cuenta" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continuar con Google" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Iniciar sesión con Passkey" }),
    ).toBeInTheDocument();
    expect(sgRoot).toHaveAttribute("dir", "ltr");
    expect(window.localStorage.getItem(AUTH_LANG_STORAGE_KEY)).toBe("es");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();

    // Switch to Arabic — RTL applies only on the auth layout, never app-wide
    fireEvent.click(screen.getByRole("button", { name: "Idioma" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "العربية" }));

    expect(
      screen.getByRole("heading", { name: "تسجيل الدخول إلى Future AGI" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("مرحبًا بعودتك. سجّل الدخول للمتابعة."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "تسجيل الدخول" }),
    ).toBeInTheDocument();
    expect(sgRoot).toHaveAttribute("dir", "rtl");
    expect(document.documentElement.getAttribute("dir")).not.toBe("rtl");
    expect(window.localStorage.getItem(AUTH_LANG_STORAGE_KEY)).toBe("ar");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();

    // App-wide useLocales (used by dashboard date pickers) stays unaffected
    const { result: appLocales } = renderHook(() => useLocales());
    expect(appLocales.current.currentLang.value).toBe("en");
  });

  it("renders in the register top nav and translates JwtRegisterView including OSS password fields", () => {
    mocks.mode = {
      isOSS: true,
      isCloud: false,
      isSuccess: true,
      accountExists: false,
      publicSignupOpen: true,
      oauthProviders: { google: false, github: false },
    };

    const { container } = renderAuthRoute(
      "/auth/jwt/register",
      <JwtRegisterView />,
    );

    const sgRoot = container.querySelector(".sg");
    expect(sgRoot).toHaveAttribute("dir", "ltr");

    const trigger = screen.getByRole("button", { name: "Language" });
    expect(trigger.closest(".sg-top-right")).not.toBeNull();
    expect(screen.getByLabelText("Set password")).toBeInTheDocument();
    expect(screen.getByLabelText("Confirm password")).toBeInTheDocument();

    // Switch to Spanish
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Español" }));

    expect(
      screen.getByRole("heading", { name: "Crea tu cuenta" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Nombre completo")).toBeInTheDocument();
    expect(screen.getByLabelText("Correo electrónico")).toBeInTheDocument();
    expect(screen.getByLabelText("Establecer contraseña")).toBeInTheDocument();
    expect(screen.getByLabelText("Confirmar contraseña")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Crear cuenta" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/¿Ya tienes una cuenta\?/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Iniciar sesión" }),
    ).toBeInTheDocument();
    expect(sgRoot).toHaveAttribute("dir", "ltr");

    // Switch to Arabic
    fireEvent.click(screen.getByRole("button", { name: "Idioma" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "العربية" }));

    expect(
      screen.getByRole("heading", { name: "إنشاء حسابك" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("تعيين كلمة المرور")).toBeInTheDocument();
    expect(screen.getByLabelText("تأكيد كلمة المرور")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "إنشاء حساب" }),
    ).toBeInTheDocument();
    expect(sgRoot).toHaveAttribute("dir", "rtl");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();
  });
});
