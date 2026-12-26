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
import PasswordSentView from "src/sections/auth/jwt/password-sent-view";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  register: vi.fn(),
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
    register: mocks.register,
    marketplaceRegister: vi.fn(),
  }),
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  setSession: vi.fn(),
  adoptRefreshCookie: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    auth: {
      login: "/login",
      config: "/accounts/config/",
      passwordResetInitiate: "/accounts/password-reset/",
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
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => true,
  startAuthentication: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/auth/signal/use-signal-canvas", () => ({
  default: () => ({ current: null }),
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
  mocks.get.mockResolvedValue({
    data: {
      result: {
        cloud: true,
        region: "us",
        available_regions: [
          { code: "us", label: "US (Ohio)", app_url: "https://app.futureagi.com" },
          { code: "eu", label: "EU (Frankfurt)", app_url: "https://eu.futureagi.com" },
        ],
      },
    },
  });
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
  window.sessionStorage.clear();
  window.history.replaceState({}, "", "/");
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  setAuthLangCode("en");
  window.localStorage.removeItem(AUTH_LANG_STORAGE_KEY);
  window.localStorage.removeItem("i18nextLng");
  window.sessionStorage.clear();
  window.history.replaceState({}, "", "/");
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
  it("renders in the login top nav, translates JwtLoginView (including RegionSelect and validation errors), sets lang/dir on auth root, and keeps RTL/locale scoped to auth", async () => {
    const { container } = renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    const sgRoot = container.querySelector(".sg");
    expect(sgRoot).toHaveAttribute("dir", "ltr");
    expect(sgRoot).toHaveAttribute("lang", "en");

    const trigger = screen.getByRole("button", { name: "Language: English" });
    expect(trigger).toHaveTextContent("English");
    expect(trigger.closest(".sg-top-right")).not.toBeNull();
    expect(
      screen.getByRole("heading", { name: "Log in to Future AGI" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with Google" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Sign in with Passkey" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("Data region")).toBeInTheDocument();

    // Switch to Spanish
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "Español" }));

    expect(
      screen.getByRole("heading", { name: "Inicia sesión en Future AGI" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Bienvenido de nuevo. Inicia sesión para continuar."),
    ).toBeInTheDocument();
    expect(screen.getByText("Región de datos")).toBeInTheDocument();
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
    const passkeyBtn = screen.getByRole("button", {
      name: "Iniciar sesión con llave de acceso",
    });
    expect(passkeyBtn).toHaveTextContent("Llave de acceso");
    expect(sgRoot).toHaveAttribute("dir", "ltr");
    expect(sgRoot).toHaveAttribute("lang", "es");
    expect(window.localStorage.getItem(AUTH_LANG_STORAGE_KEY)).toBe("es");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();

    // Submit empty login form in Spanish — assert translated Yup validation errors
    fireEvent.click(screen.getByRole("button", { name: "Iniciar sesión" }));
    expect(
      await screen.findByText("El correo electrónico es obligatorio"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("La contraseña es requerida"),
    ).toBeInTheDocument();

    // Switch to Chinese — verify 'cn' maps to BCP-47 'zh' on auth root
    fireEvent.click(screen.getByRole("button", { name: "Idioma: Español" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "中文" }));
    expect(sgRoot).toHaveAttribute("lang", "zh");
    expect(sgRoot).toHaveAttribute("dir", "ltr");

    // Switch to Arabic — RTL applies only on the auth layout, never app-wide
    fireEvent.click(screen.getByRole("button", { name: "语言: 中文" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "العربية" }));

    expect(
      screen.getByRole("heading", { name: "تسجيل الدخول إلى Future AGI" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("مرحبًا بعودتك. سجّل الدخول للمتابعة."),
    ).toBeInTheDocument();
    expect(screen.getByText("منطقة البيانات")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "تسجيل الدخول" }),
    ).toBeInTheDocument();
    expect(sgRoot).toHaveAttribute("dir", "rtl");
    expect(sgRoot).toHaveAttribute("lang", "ar");
    expect(document.documentElement.getAttribute("dir")).not.toBe("rtl");
    expect(window.localStorage.getItem(AUTH_LANG_STORAGE_KEY)).toBe("ar");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();

    // App-wide useLocales (used by dashboard date pickers) stays unaffected
    const { result: appLocales } = renderHook(() => useLocales());
    expect(appLocales.current.currentLang.value).toBe("en");
  });

  it("renders in the register top nav, translates JwtRegisterView including OSS password fields, and shows translated validation errors on empty submit in es", async () => {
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
    expect(sgRoot).toHaveAttribute("lang", "en");

    const trigger = screen.getByRole("button", { name: "Language: English" });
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
    expect(sgRoot).toHaveAttribute("lang", "es");

    // Submit empty register form in Spanish — assert translated Yup validation errors
    fireEvent.click(screen.getByRole("button", { name: "Crear cuenta" }));
    expect(
      await screen.findByText("El nombre completo es obligatorio"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("El correo electrónico es obligatorio"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("La contraseña es requerida"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("Por favor confirma tu contraseña"),
    ).toBeInTheDocument();

    // Switch to Arabic
    fireEvent.click(screen.getByRole("button", { name: "Idioma: Español" }));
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
    expect(sgRoot).toHaveAttribute("lang", "ar");
    expect(window.localStorage.getItem("i18nextLng")).toBeNull();
  });

  it("translates post-sign-up PasswordSentView copy under the selected auth locale", () => {
    setAuthLangCode("es");
    renderAuthRoute(
      "/auth/jwt/register",
      <PasswordSentView
        email="ana@example.com"
        setRegisterSuccess={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("heading", { name: "Establece tu contraseña" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Abre el enlace que enviamos a tu correo para establecer tu contraseña.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Correo electrónico")).toHaveValue(
      "ana@example.com",
    );
    expect(screen.getByRole("button", { name: "Reenviar" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Volver al registro" }),
    ).toBeInTheDocument();
  });

  it("tags each language option with its own BCP-47 lang attribute and translates server error alerts at render time in es", async () => {
    mocks.post.mockRejectedValueOnce({
      result: { error: "Invalid credentials" },
    });

    renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    fireEvent.click(screen.getByRole("button", { name: "Language: English" }));
    expect(screen.getByText("Español")).toHaveAttribute("lang", "es");
    expect(screen.getByText("中文")).toHaveAttribute("lang", "zh");
    expect(screen.getByText("العربية")).toHaveAttribute("lang", "ar");

    fireEvent.click(screen.getByRole("menuitem", { name: "Español" }));

    fireEvent.change(screen.getByLabelText("Correo electrónico"), {
      target: { value: "user@example.com" },
    });
    fireEvent.change(screen.getByLabelText("Contraseña"), {
      target: { value: "wrong-password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Iniciar sesión" }));

    expect(
      await screen.findByText(
        "Ingresa una combinación válida de correo electrónico y contraseña",
      ),
    ).toBeInTheDocument();
  });

  it("translates both headline and next-step OAuth denial lines in es at render time", () => {
    setAuthLangCode("es");
    window.history.replaceState(
      {},
      "",
      "/auth/jwt/login?denied=true&reason_code=email_unverified",
    );

    renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    expect(
      screen.getByText(
        "Tu proveedor no ha verificado la dirección de correo electrónico de esta cuenta, por lo que no podemos iniciar sesión con ella.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /Verifica la dirección con tu proveedor e inténtalo de nuevo, o/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", {
        name: "regístrate con tu correo electrónico",
      }),
    ).toBeInTheDocument();
    window.history.replaceState({}, "", "/");
  });

  it("translates register headline, Marketplace next-step, and Marketplace sign-in notice in es", () => {
    setAuthLangCode("es");
    window.history.replaceState(
      {},
      "",
      "/auth/jwt/register?onboarding_gcp_token=tok&denied=true&reason_code=email_unverified",
    );

    renderAuthRoute("/auth/jwt/register", <JwtRegisterView />);

    expect(
      screen.getByText(
        "Tu proveedor no ha verificado la dirección de correo electrónico de esta cuenta, por lo que no podemos iniciar sesión con ella.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Tu registro de Google Cloud Marketplace sigue abierto. Para completarlo, verifica la dirección con tu proveedor y continúa con Google o GitHub, o regístrate con tu nombre y correo.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Iniciar sesión en una cuenta existente no completará tu registro de Google Cloud Marketplace.",
      ),
    ).toBeInTheDocument();
  });

  it("translates register network error alert in es at render time", async () => {
    mocks.register.mockRejectedValueOnce({ transportCode: "ERR_NETWORK" });
    setAuthLangCode("es");

    renderAuthRoute("/auth/jwt/register", <JwtRegisterView />);

    fireEvent.change(screen.getByLabelText("Nombre completo"), {
      target: { value: "Ana Lopez" },
    });
    fireEvent.change(screen.getByLabelText("Correo electrónico"), {
      target: { value: "ana@example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Crear cuenta" }));

    expect(
      await screen.findByText(
        "No se puede conectar con el servidor. Comprueba tu conexión e inténtalo de nuevo.",
      ),
    ).toBeInTheDocument();
  });

  it("translates deactivated session alert and password success notices on JwtLoginView in es", () => {
    setAuthLangCode("es");
    window.sessionStorage.setItem(
      "auth_error",
      "Your account has been deactivated. Please contact your administrator.",
    );
    window.sessionStorage.setItem(
      "passwordSuccessNotice",
      JSON.stringify({ id: "reset", at: Date.now() }),
    );

    renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    expect(
      screen.getByText(
        "Tu cuenta ha sido desactivada. Comunícate con tu administrador.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Nueva contraseña establecida correctamente"),
    ).toBeInTheDocument();

    cleanup();
    window.sessionStorage.setItem(
      "passwordSuccessNotice",
      JSON.stringify({ id: "invite", at: Date.now() }),
    );

    renderAuthRoute("/auth/jwt/login", <JwtLoginView />);

    expect(
      screen.getByText("Contraseña establecida correctamente. Inicia sesión."),
    ).toBeInTheDocument();
  });
});
