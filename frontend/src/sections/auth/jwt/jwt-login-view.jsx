import React, { useCallback, useEffect } from "react";
import {
  passkeyCredentialBody,
  passkeyOptionsBody,
} from "src/auth/passkey-requests";
import * as Yup from "yup";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";

import { useAuthContext } from "src/auth/hooks";
import { adoptRefreshCookie, setSession } from "src/auth/context/jwt/utils";

import FormProvider from "src/components/hook-form";
import { useSearchParams, useNavigate, useLocation } from "react-router-dom";
import { useRef } from "react";
import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";
import axiosInstance, { endpoints } from "src/utils/axios";
import { LOGIN_ERROR_CODES } from "src/utils/constants";
import { loginFailure } from "src/utils/authOutcomeEvents";
import { useSnackbar } from "src/components/snackbar";
import { useMutation } from "@tanstack/react-query";
import { useParams } from "src/routes/hooks";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import logger from "src/utils/logger";
import RegionSelect from "src/components/RegionSelect";
import {
  browserSupportsWebAuthn,
  startAuthentication,
} from "@simplewebauthn/browser";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  clearPendingAuthMethod,
  getLastAuthMethod,
  markAuthMethodPending,
} from "src/auth/last-auth-method";
import {
  Alert,
  Button,
  Ic,
  LinkBtn,
  Or,
  Provider,
  RHFCheck,
  RHFField,
  Wait,
} from "src/sections/auth/signal/parts";
import { consumePasswordSuccessNotice } from "./password-success-notice";
import { redirectHostForLog } from "./sso-redirect";
import { isValidUtm } from "src/utils/utmUtils";
import { safeInAppPath } from "src/utils/safeInAppPath";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { clearTwoFactorChallenge } from "src/utils/twoFactorChallenge";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import { isOmegaConsoleEnabled } from "src/sections/omega/shell/flags";
import {
  readSessionUserId,
  readStoredRedirectUrl,
  resolveSectionLandingPath,
} from "src/sections/omega/shell/products";
import {
  CONTACT_US_URL,
  GITHUB_WORK_EMAIL_HINT,
  MARKETPLACE_LINK_NOTICE,
  OAUTH_DENIAL,
  RETRYABLE_DENIALS,
  decodeReason,
  getOAuthDenial,
  lastSocialProvider,
  marketplaceSignInLink,
  marketplaceSignupStarted,
  rememberSocialProvider,
  stripDenialParams,
} from "./social-signup";
import RecaptchaAlert from "./recaptcha-alert";
import { useAuthTranslate } from "src/locales/use-locales";

// ----------------------------------------------------------------------

// Set below and matched when rendering, so both use the same text.
const NO_ACCOUNT =
  "No account found with this email. Please sign up to create one";
const INVALID = "Enter a valid Email and password combination";

const OAUTH_DENIAL_TRANSLATION_KEYS = {
  [OAUTH_DENIAL.workEmailRequired]: "auth.oauthDenialWorkEmailRequired",
  [OAUTH_DENIAL.callbackFailed]: "auth.oauthDenialCallbackFailed",
  [OAUTH_DENIAL.cancelled]: "auth.oauthDenialCancelled",
  [OAUTH_DENIAL.codeRejected]: "auth.oauthDenialCodeRejected",
  [OAUTH_DENIAL.emailUnverified]: "auth.oauthDenialEmailUnverified",
  [OAUTH_DENIAL.accountInactive]: "auth.oauthDenialAccountInactive",
  [OAUTH_DENIAL.accountExists]: "auth.oauthDenialAccountExists",
  [OAUTH_DENIAL.accountAmbiguous]: "auth.oauthDenialAccountAmbiguous",
  [OAUTH_DENIAL.marketplaceExpired]: "auth.oauthDenialMarketplaceExpired",
};

const LOGIN_ERROR_TRANSLATION_KEYS = {
  [INVALID]: "auth.invalidCredentials",
  "Account temporarily blocked due to too many failed attempts.":
    "auth.accountBlocked",
  "reCAPTCHA verification failed. Please try again.": "auth.recaptchaFailed",
  "Your account has been deactivated. Please contact your organization admin.":
    "auth.accountDeactivated",
  "Your account has been deactivated. Please contact your administrator.":
    "auth.accountDeactivatedAdmin",
  "An unexpected error occurred": "auth.unexpectedError",
  "Login failed": "auth.loginFailed",
  "Access Denied": "auth.accessDenied",
};

const LOGIN_NOTICE_TRANSLATION_KEYS = {
  "Passkey sign-in was cancelled.": "auth.passkeyCancelled",
  "Failed to accept invitation": "auth.inviteAcceptFailed",
  "New password set successfully": "auth.passwordResetSuccess",
  "Password set successfully. Please log in.": "auth.passwordInviteSetSuccess",
};

const BLOCKED_MINUTES_PATTERN =
  /^Account temporarily blocked\. Please try again in (\d+) minutes\.$/;

export default function JwtLoginView() {
  const { t } = useAuthTranslate();
  const { login } = useAuthContext();
  const postLoginPath = usePostLoginPath();
  const router = useRouter();
  const [errorMsg, setErrorMsg] = useState("");
  const [searchParams] = useSearchParams();
  // Only apply OSS treatment on a confirmed "oss" response; a failed
  // deployment-info read falls back to the full login (social/SSO shown).
  const {
    isOSS,
    accountExists,
    publicSignupOpen,
    oauthProviders = { google: true, github: true },
    isSuccess: modeConfirmed,
  } = useDeploymentMode();
  const showSocial = !(modeConfirmed && isOSS);
  const selfHostedSignupClosed =
    modeConfirmed && isOSS && accountExists && !publicSignupOpen;
  const returnTo = resolvePostLoginTarget(searchParams.get("returnTo"), {
    isOSS,
  });
  // Persist returnTo on a login action so it survives flows that drop the
  // URL param (OAuth round-trip, login → setup-org).
  const persistReturnTo = () => {
    if (returnTo) {
      localStorage.setItem("redirectUrl", returnTo);
    }
  };
  const navigate = useNavigate();
  const { search } = useLocation();
  // Messages the card shows above the form: a password set on the reset or
  // invitation page, or a cancelled passkey prompt.
  const [notice, setNotice] = useState(null);
  const passkeyAttempt = useRef(0);
  const lastUsed = getLastAuthMethod();
  const { enqueueSnackbar } = useSnackbar();
  const { uuid, token } = useParams();

  const navigateAfterSignIn = (target) => {
    // Leave the invitation document and its page-lifetime replay block behind.
    if (token) window.location.replace(target);
    else router.push(target);
  };
  const returnAfterSignIn = () => {
    const storedReturnTo = resolvePostLoginTarget(readStoredRedirectUrl(), {
      isOSS,
    });
    if (returnTo) localStorage.setItem("initial-render", "done");
    localStorage.removeItem("redirectUrl");
    const signedInUserId = readSessionUserId();
    const target =
      returnTo ||
      storedReturnTo ||
      (signedInUserId &&
        resolveSectionLandingPath({
          isOSS,
          userId: signedInUserId,
          omegaEnabled: isOmegaConsoleEnabled(),
        })) ||
      postLoginPath;
    navigateAfterSignIn(target);
  };

  const [inviteFailed, setInviteFailed] = useState(false);
  // No reCAPTCHA token could be obtained for the last submit.
  const [recaptchaFailed, setRecaptchaFailed] = useState(false);
  // A refused social sign-in this page recognises ({ kind, message }).
  const [denial, setDenial] = useState(null);
  // Provider whose redirect is in progress; the social buttons stay disabled
  // until the browser leaves the page.
  const [socialLoading, setSocialLoading] = useState("");

  useEffect(() => {
    // Back from the provider can restore this page from the bfcache with the
    // buttons still disabled.
    const resetSocialLoading = (event) => {
      if (event.persisted) setSocialLoading("");
    };
    window.addEventListener("pageshow", resetSocialLoading);
    return () => window.removeEventListener("pageshow", resetSocialLoading);
  }, []);

  const { mutate: acceptInvitation } = useMutation({
    mutationFn: () =>
      axiosInstance.get(endpoints.invite.accept_invitation(uuid, token)),
    // onError shows the message on the card; skip the global error toast.
    meta: { errorHandled: true },
    onSuccess: (response) => {
      // Replace the accept step, so Back never returns to a used link.
      navigate(`/auth/jwt/invitation/set-password/${uuid}/${token}`, {
        replace: true,
        state: {
          email: response.data?.email,
          orgName: response.data?.org_name,
          invitedBy: response.data?.invited_by,
        },
      });
    },
    onError: (error) => {
      setInviteFailed(true);
      // If user is logged in as different user, redirect to the invite page
      // which has proper UI for handling this case
      if (error?.code === "authenticated_user_mismatch") {
        navigate(`/auth/jwt/invitation/set-password/${uuid}/${token}`, {
          replace: true,
        });
        return;
      }
      // Shown on the log-in card the user lands on, like the other
      // messages on this page.
      setNotice({
        kind: "warn",
        text:
          error?.error ||
          error?.message ||
          error?.detail ||
          "Failed to accept invitation",
      });
    },
  });

  const locallyExtractUtmParams = useCallback(() => {
    const params = new URLSearchParams(search);
    const utmParams = new URLSearchParams();
    const utmKeys = ["utm_source", "utm_medium", "utm_campaign"];

    utmKeys.forEach((key) => {
      const val = params.get(key);
      if (isValidUtm(val)) utmParams.set(key, val);
    });

    // URLSearchParams.get has already decoded the value; a value that is not
    // a plain in-app path carries no UTM keys worth keeping.
    const returnTo = safeInAppPath(params.get("returnTo"));
    if (returnTo) {
      const innerUrl = new URL(returnTo, window.location.origin);
      const innerParams = new URLSearchParams(innerUrl.search);

      utmKeys.forEach((key) => {
        const val = innerParams.get(key);
        if (isValidUtm(val)) utmParams.set(key, val);
      });
    }

    const utmString = utmParams.toString();
    if (utmString) {
      localStorage.setItem("utm_params", utmString);
    }
  }, [search]);

  useEffect(() => {
    locallyExtractUtmParams();
  }, [locallyExtractUtmParams]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const isDenied = params.get("denied");
    const oauthDenial = getOAuthDenial(params);

    if (oauthDenial || isDenied === "true") {
      // Back from a denied Google, GitHub or SSO sign-in.
      clearPendingAuthMethod();
      const provider = lastSocialProvider();
      trackEvent(Events.authDeniedShown, {
        reason_code: oauthDenial?.kind || "generic",
        ...(provider ? { provider } : {}),
      });
      const cleanedSearch = stripDenialParams(window.location.search);
      if (cleanedSearch !== window.location.search) {
        navigate(
          `${window.location.pathname}${cleanedSearch}${window.location.hash}`,
          { replace: true },
        );
      }
    }
    if (oauthDenial) {
      setDenial(oauthDenial);
      setErrorMsg(oauthDenial.message);
    } else if (isDenied === "true") {
      // Other refusals (SAML and older callbacks) keep showing their text.
      setErrorMsg(decodeReason(params.get("reason")) || "Access Denied");
    }

    // Show deactivation error passed from axios interceptor
    const authError = sessionStorage.getItem("auth_error");
    if (authError) {
      setErrorMsg(authError);
      sessionStorage.removeItem("auth_error");
    }

    if (token) {
      acceptInvitation();
    } else {
      // The reset, invitation and sign-up pages leave a notice; the card shows
      // it once.
      consumePasswordSuccessNotice((text, { variant }) =>
        setNotice({ kind: variant === "success" ? "ok" : variant, text }),
      );
    }
  }, []);

  const LoginSchema = Yup.object().shape({
    email: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required(t("auth.emailRequired", { defaultValue: "Email is required" }))
      .email(
        t("auth.emailInvalid", {
          defaultValue: "Email must be a valid email address",
        }),
      ),
    password: Yup.string().required(
      t("auth.passwordRequired", { defaultValue: "Password is required" }),
    ),
    rememberMe: Yup.boolean(),
  });

  const defaultValues = {
    email: "",
    password: "",
    rememberMe: true,
  };

  const methods = useForm({
    resolver: yupResolver(LoginSchema),
    defaultValues,
  });

  const {
    handleSubmit,
    formState: { isSubmitting },
  } = methods;

  const onSubmit = handleSubmit(async (data) => {
    persistReturnTo();
    markAuthMethodPending("email");
    setNotice(null);
    setErrorMsg("");
    setRecaptchaFailed(false);
    // isSubmitting keeps Log in spinning while the token is fetched; the
    // service bounds that wait, and never returns an empty token when a site
    // key is configured.
    let token;
    try {
      token = await getRecaptchaToken("login");
    } catch (err) {
      trackEvent(Events.loginFailed, {
        reason_code: "recaptcha_not_ready",
        status_code: 0,
      });
      setRecaptchaFailed(true);
      return;
    }

    trackEvent(Events.loginClicked, {
      [PropertyName.status]: true,
    });
    // trackEvent(Events.loginStarted);
    try {
      const response = await axiosInstance.post(endpoints.auth.login, {
        email: data.email,
        password: data.password,
        remember_me: data.rememberMe,
        recaptcha_response: token,
      });
      // trackEvent(Events.loginCompleted);

      if (response.status === 200) {
        const isExistingInviteReturn = returnTo?.startsWith(
          "/auth/jwt/invitation/accept-existing/",
        );
        // User was removed from their org — redirect to org-removed page
        // unless they signed in to accept an existing-user organization invite.
        if (response.data.requires_org_setup && !isExistingInviteReturn) {
          setSession(response.data.access, null);
          // The API keeps the refresh token in its HttpOnly cookie.
          if (!response.data.refresh) adoptRefreshCookie();
          // This sign-in's account is read on the next page load; an id the
          // tab kept from an earlier account must not name it until then.
          sessionStorage.removeItem(SS_KEY_USER_ID);
          navigateAfterSignIn(paths.auth.jwt.org_removed);
          return;
        }
        // User has 2FA enabled — redirect to 2FA verification
        if (response.data.requires_two_factor) {
          navigate(paths.auth.jwt.twoFactor, {
            state: {
              challengeToken: response.data.challenge_token,
              methods: response.data.methods,
            },
          });
          return;
        }
        await login(response);
        clearTwoFactorChallenge();
        if (response.data.new_org && !isExistingInviteReturn) {
          localStorage.setItem("signupProvider", "email");
          navigateAfterSignIn(paths.auth.jwt.setup_org);
        } else {
          returnAfterSignIn();
        }
      }
    } catch (error) {
      clearPendingAuthMethod();
      trackEvent(Events.loginFailed, loginFailure(error));
      const errorCode = error?.result?.error_code || error?.error_code;
      if (errorCode) {
        switch (errorCode) {
          case LOGIN_ERROR_CODES.IP_BLOCKED:
          case LOGIN_ERROR_CODES.IP_RATE_LIMITED:
            enqueueSnackbar(
              error?.result?.error ||
                "Your IP has been temporarily blocked. Please try again later.",
              { variant: "error" },
            );
            break;

          case LOGIN_ERROR_CODES.ACCOUNT_BLOCKED:
          case LOGIN_ERROR_CODES.TOO_MANY_ATTEMPTS: {
            const remaining = error?.result?.block_time_remaining;
            const minutes = remaining ? Math.ceil(remaining / 60) : null;
            setErrorMsg(
              minutes
                ? `Account temporarily blocked. Please try again in ${minutes} minutes.`
                : "Account temporarily blocked due to too many failed attempts.",
            );
            break;
          }

          case LOGIN_ERROR_CODES.RECAPTCHA_FAILED:
            setErrorMsg("reCAPTCHA verification failed. Please try again.");
            break;

          case LOGIN_ERROR_CODES.INVALID_CREDENTIALS:
            setErrorMsg(INVALID);
            break;

          case LOGIN_ERROR_CODES.ACCOUNT_DEACTIVATED:
            setErrorMsg(
              error?.result?.message ||
                "Your account has been deactivated. Please contact your organization admin.",
            );
            break;

          case LOGIN_ERROR_CODES.SERVICE_UNAVAILABLE:
          case LOGIN_ERROR_CODES.UNEXPECTED_ERROR:
          default:
            setErrorMsg(
              error?.result?.message ||
                error?.result?.error ||
                "An unexpected error occurred",
            );
            break;
        }
      } else {
        // Backward compatibility fallback for responses without error_code
        const raw = error;
        const message =
          typeof raw === "object" && raw?.[0] === "I"
            ? Object.keys(raw)
                .filter((key) => !isNaN(key))
                .sort((a, b) => a - b)
                .map((key) => raw[key])
                .join("")
            : error?.detail || error?.result?.error || "Login failed";
        if (message.includes("IP address temporarily blocked")) {
          enqueueSnackbar(message, { variant: "error" });
        } else if (error?.detail === "User not found") {
          setErrorMsg(NO_ACCOUNT);
        } else if (error?.result?.error === "Account deactivated") {
          setErrorMsg(
            error?.result?.message ||
              "Your account has been deactivated. Please contact your organization admin.",
          );
        } else if (error?.result?.error === "Invalid credentials") {
          setErrorMsg(INVALID);
        } else {
          setErrorMsg(
            typeof error === "string"
              ? error
              : error?.detail ||
                  error?.result?.error ||
                  "An unexpected error occurred",
          );
        }
      }
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Login attempt failed (expected)", error);
      } else {
        logger.error("Login attempt failed", error);
      }
    }
  });

  const [passkeyLoading, setPasskeyLoading] = useState(false);

  const handlePasskeyLogin = async () => {
    const attempt = ++passkeyAttempt.current;
    try {
      persistReturnTo();
      setNotice(null);
      setErrorMsg("");
      markAuthMethodPending("passkey");
      setPasskeyLoading(true);
      // Get authentication options from server
      const optionsRes = await axiosInstance.post(
        endpoints.passkey.authenticateOptions,
        passkeyOptionsBody(),
      );
      const options = optionsRes.data;
      // A newer attempt started while the options were loading.
      if (attempt !== passkeyAttempt.current) {
        clearPendingAuthMethod();
        return;
      }

      // Trigger browser WebAuthn ceremony
      const assertionResponse = await startAuthentication({
        optionsJSON: options,
      });

      // Verify with server
      const verifyRes = await axiosInstance.post(
        endpoints.passkey.authenticateVerify,
        passkeyCredentialBody(assertionResponse, {
          session_id: options.session_id,
        }),
      );

      if (verifyRes.status === 200) {
        await login(verifyRes);
        returnAfterSignIn();
      }
    } catch (error) {
      clearPendingAuthMethod();
      if (error?.name === "NotAllowedError") {
        setNotice({ kind: "warn", text: "Passkey sign-in was cancelled." });
      } else {
        enqueueSnackbar(
          error?.detail || error?.error || "Passkey sign-in failed.",
          { variant: "error" },
        );
      }
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Passkey login failed (expected)", error);
      } else {
        logger.error("Passkey login failed", error);
      }
    } finally {
      // A newer attempt owns the loading state.
      if (attempt === passkeyAttempt.current) setPasskeyLoading(false);
    }
  };

  const handleSsoLogin = () => {
    persistReturnTo();
    markAuthMethodPending("sso");
    // Navigate to SSO login page
    navigate(paths.auth.jwt.sso);
  };

  const handleServiceProvider = async (provider, options) => {
    if (socialLoading) return;
    setSocialLoading(provider);
    persistReturnTo();
    markAuthMethodPending(provider);
    trackEvent(Events.ssoLoginClicked, {
      [PropertyName.mode]: provider,
    });
    try {
      // withCredentials keeps the cookie that ties the provider's callback to
      // this browser.
      const response = await axiosInstance.get(
        endpoints.auth.service(provider, undefined, options),
        { withCredentials: true },
      );
      // The URL's query carries the sign-in's state, so log the host only.
      logger.debug("Service provider response:", {
        provider,
        host: redirectHostForLog(response.data?.result?.url),
      });

      if (response.data?.result?.url) {
        if (returnTo) {
          localStorage.setItem("redirectUrl", returnTo);
        }
        rememberSocialProvider(provider);
        window.location.href = response.data.result.url;
      } else {
        clearPendingAuthMethod();
        setSocialLoading("");
        logger.error("Missing URL in response:", response.data);
        enqueueSnackbar("Invalid response from authentication service", {
          variant: "error",
        });
      }
    } catch (error) {
      clearPendingAuthMethod();
      setSocialLoading("");
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Error during social login (expected)", error);
      } else {
        logger.error("Error during social login:", error);
      }
      if (error.response?.status === 302 && error.response?.headers?.reason) {
        enqueueSnackbar(error.response.headers.reason, { variant: "error" });
      } else {
        enqueueSnackbar(error?.response?.data?.message || "Failed to login", {
          variant: "error",
        });
      }
    }
  };

  // Provider of the refused attempt, when a retry can repeat it. The register
  // page leaves none for a Marketplace sign-up, whose token a retry cannot
  // send; the banner then offers no retry.
  const retryProvider = lastSocialProvider();

  const handleRetrySocial = () => {
    setDenial(null);
    setErrorMsg("");
    handleServiceProvider(retryProvider);
  };

  const handleUseDifferentGoogleAccount = () => {
    setDenial(null);
    setErrorMsg("");
    handleServiceProvider("google", { selectAccount: true });
  };

  // The banner offers a next step only while it shows the refusal itself.
  const shownDenial =
    denial && errorMsg === denial.message ? denial.kind : null;

  // A Google Marketplace sign-up whose onboarding this page cannot keep: the
  // callback says the onboarding can no longer finish, or this tab started a
  // Marketplace sign-up and the callback could not tell which sign-in it
  // ended, or the buyer followed the sign-up page's sign-in link, which
  // carries only a marker and never the onboarding token. For as long as the
  // page holds any of these, it sends the buyer back to their Marketplace
  // link, under whatever message the banner shows, and offers no Google or
  // GitHub sign-in and no sign-up: they would make a separate account outside
  // the Marketplace subscription. Email, passkey and SSO sign-in only reach
  // accounts that exist.
  const marketplaceRefusal =
    marketplaceSignInLink(searchParams) ||
    denial?.kind === OAUTH_DENIAL.marketplaceExpired ||
    (!!denial && marketplaceSignupStarted());
  const showSocialSignIn = showSocial && !marketplaceRefusal;
  // The refusal whose own next step the banner offers.
  const nextStep = marketplaceRefusal ? null : shownDenial;

  const translateErrorMessage = (msg) => {
    if (!msg) return msg;
    if (shownDenial && OAUTH_DENIAL_TRANSLATION_KEYS[shownDenial]) {
      return t(OAUTH_DENIAL_TRANSLATION_KEYS[shownDenial], {
        defaultValue: msg,
      });
    }
    if (Object.hasOwn(LOGIN_ERROR_TRANSLATION_KEYS, msg)) {
      return t(LOGIN_ERROR_TRANSLATION_KEYS[msg], { defaultValue: msg });
    }
    const blockedMatch =
      typeof msg === "string" ? msg.match(BLOCKED_MINUTES_PATTERN) : null;
    if (blockedMatch) {
      return t("auth.accountBlockedMinutes", {
        defaultValue:
          "Account temporarily blocked. Please try again in {{minutes}} minutes.",
      }).replace("{{minutes}}", blockedMatch[1]);
    }
    return msg;
  };

  const translateNoticeText = (text) => {
    if (text && Object.hasOwn(LOGIN_NOTICE_TRANSLATION_KEYS, text)) {
      return t(LOGIN_NOTICE_TRANSLATION_KEYS[text], { defaultValue: text });
    }
    return text;
  };

  const noAccount = errorMsg === NO_ACCOUNT;
  const showPasskey = browserSupportsWebAuthn();
  const showSso = showSocial;
  const showGoogle = showSocialSignIn && oauthProviders.google;
  const showGithub = showSocialSignIn && oauthProviders.github;
  // Google and GitHub go when unconfigured or a Marketplace refusal is held;
  // the remaining providers fill the row. On OSS/self-hosted installs where
  // social sign-in is off, passkey sign-in still stays available whenever the
  // browser supports WebAuthn.
  const providerCount =
    (showGoogle ? 1 : 0) +
    (showGithub ? 1 : 0) +
    (showSso ? 1 : 0) +
    (showPasskey ? 1 : 0);
  const activeProviderCount = providerCount;
  const providerGrid =
    activeProviderCount === 3
      ? "sg-grid3"
      : activeProviderCount > 1
        ? "sg-grid2"
        : undefined;

  const renderProviders = (showSocial || showPasskey) && (
    <>
      <div className={providerGrid}>
        {showGoogle && (
          <Provider
            icon={Ic.google(16)}
            label="Google"
            ariaLabel={t("auth.continueWithGoogle", {
              defaultValue: "Continue with Google",
            })}
            last={lastUsed === "google"}
            lastLabel={t("auth.lastUsed", { defaultValue: "Last used" })}
            busy={socialLoading === "google"}
            disabled={!!socialLoading || passkeyLoading}
            onClick={() => handleServiceProvider("google")}
          />
        )}
        {showGithub && (
          <Provider
            icon={Ic.github(16)}
            label="GitHub"
            ariaLabel={t("auth.continueWithGithub", {
              defaultValue: "Continue with GitHub",
            })}
            last={lastUsed === "github"}
            lastLabel={t("auth.lastUsed", { defaultValue: "Last used" })}
            busy={socialLoading === "github"}
            disabled={!!socialLoading || passkeyLoading}
            onClick={() => handleServiceProvider("github")}
          />
        )}
        {showSso && (
          <Provider
            icon={Ic.sso(16)}
            label="SSO"
            ariaLabel={t("auth.continueWithSso", {
              defaultValue: "Continue with SSO/SAML",
            })}
            last={lastUsed === "sso"}
            lastLabel={t("auth.lastUsed", { defaultValue: "Last used" })}
            disabled={!!socialLoading || passkeyLoading}
            onClick={handleSsoLogin}
          />
        )}
        {showPasskey && (
          <Provider
            icon={Ic.key(16)}
            label={t("auth.passkeyLabel", { defaultValue: "Passkey" })}
            ariaLabel={t("auth.signInWithPasskey", {
              defaultValue: "Sign in with Passkey",
            })}
            last={lastUsed === "passkey"}
            lastLabel={t("auth.lastUsed", { defaultValue: "Last used" })}
            busy={passkeyLoading}
            disabled={!!socialLoading}
            onClick={handlePasskeyLogin}
          />
        )}
      </div>
      <Or label={t("auth.or", { defaultValue: "or" })} />
    </>
  );

  const renderForm = (
    <>
      <div>
        <h1 className="sg-title">
          {t("auth.loginTitle", { defaultValue: "Log in to Future AGI" })}
        </h1>
        <div className="sg-sub">
          {t("auth.loginSubtitle", {
            defaultValue: "Welcome back. Log in to continue.",
          })}
        </div>
      </div>
      <RegionSelect />
      {renderProviders}
      {notice && (
        <Alert kind={notice.kind}>{translateNoticeText(notice.text)}</Alert>
      )}
      {!!errorMsg && !noAccount && (
        <Alert kind={/different tab/i.test(errorMsg) ? "warn" : "bad"}>
          {/* Own element, so the refusal text stays a whole match apart from
              the next-step line below it. */}
          <span className="sg-alert-line">
            {translateErrorMessage(errorMsg)}
          </span>
          {marketplaceRefusal && (
            <span className="sg-alert-line">
              {t("auth.marketplaceLinkNotice", {
                defaultValue: MARKETPLACE_LINK_NOTICE,
              })}
            </span>
          )}
          {nextStep === OAUTH_DENIAL.callbackFailed && (
            <span className="sg-alert-line">
              {t("auth.oauthCallbackRetryHint", {
                defaultValue:
                  "Try again, or sign in with your email and password.",
              })}
            </span>
          )}
          {nextStep === OAUTH_DENIAL.emailUnverified && (
            <span className="sg-alert-line">
              {t("auth.oauthEmailUnverifiedPrefix", {
                defaultValue:
                  "Verify the address with your provider and try again, or",
              })}{" "}
              <LinkBtn to={paths.auth.jwt.register}>
                {t("auth.oauthEmailUnverifiedLink", {
                  defaultValue: "sign up with your email address",
                })}
              </LinkBtn>
              .
            </span>
          )}
          {nextStep === OAUTH_DENIAL.workEmailRequired && (
            <>
              {retryProvider === "github" && (
                <span className="sg-alert-line">
                  {t("auth.githubWorkEmailHint", {
                    defaultValue: GITHUB_WORK_EMAIL_HINT,
                  })}
                </span>
              )}
              <span className="sg-alert-line">
                <LinkBtn
                  disabled={!!socialLoading || passkeyLoading}
                  onClick={handleUseDifferentGoogleAccount}
                >
                  {t("auth.useDifferentGoogleAccount", {
                    defaultValue: "Use a different Google account",
                  })}
                </LinkBtn>
                ,{" "}
                <LinkBtn to={paths.auth.jwt.register}>
                  {t("auth.signUpWithWorkEmail", {
                    defaultValue: "Sign up with your work email",
                  })}
                </LinkBtn>{" "}
                {t("auth.or", { defaultValue: "or" })}{" "}
                <a
                  className="sg-link"
                  href={CONTACT_US_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t("auth.contactUsLower", { defaultValue: "contact us" })}
                </a>
                .
              </span>
            </>
          )}
          {(nextStep === OAUTH_DENIAL.accountInactive ||
            nextStep === OAUTH_DENIAL.accountAmbiguous) && (
            <span className="sg-alert-line">
              {nextStep === OAUTH_DENIAL.accountInactive
                ? t("auth.ifAdministratorPrefix", {
                    defaultValue: "If you are the administrator,",
                  })
                : t("auth.forHelpResolvingPrefix", {
                    defaultValue: "For help resolving this,",
                  })}{" "}
              <a
                className="sg-link"
                href={CONTACT_US_URL}
                target="_blank"
                rel="noopener noreferrer"
              >
                {t("auth.contactUsLower", { defaultValue: "contact us" })}
              </a>
              .
            </span>
          )}
          {nextStep === OAUTH_DENIAL.accountExists && (
            <span className="sg-alert-line">
              {t("auth.accountExistsPrefix", {
                defaultValue:
                  "Sign in to that account with its email and password, or",
              })}{" "}
              <a className="sg-link" href={paths.auth.jwt["forget-password"]}>
                {t("auth.resetPasswordLink", {
                  defaultValue: "reset the password",
                })}
              </a>
              .
            </span>
          )}
          {RETRYABLE_DENIALS.has(nextStep) && retryProvider && (
            <span className="sg-alert-line">
              <LinkBtn disabled={!!socialLoading} onClick={handleRetrySocial}>
                {t("auth.tryAgain", { defaultValue: "Try again" })}
              </LinkBtn>
            </span>
          )}
        </Alert>
      )}
      {/* With no banner to hold it, the Marketplace next step shows on its
          own. */}
      {marketplaceRefusal && !errorMsg && (
        <Alert kind="info">
          {t("auth.marketplaceLinkNotice", {
            defaultValue: MARKETPLACE_LINK_NOTICE,
          })}
        </Alert>
      )}
      {recaptchaFailed && (
        <RecaptchaAlert onRetry={onSubmit} disabled={isSubmitting} />
      )}
      <RHFField
        name="email"
        label={t("auth.emailLabel", { defaultValue: "Email address" })}
        placeholder={t("auth.emailPlaceholder", {
          defaultValue: "you@company.com",
        })}
        autoComplete="email"
        error={
          noAccount ? (
            selfHostedSignupClosed ? (
              t("auth.noAccountInvite", {
                defaultValue:
                  "No account found with this email. Ask your workspace admin for an invite.",
              })
            ) : (
              <>
                {t("auth.noAccountPrefix", {
                  defaultValue: "No account found with this email. Please",
                })}{" "}
                <LinkBtn to={paths.auth.jwt.register + search}>
                  {t("auth.signUpLink", { defaultValue: "sign up" })}
                </LinkBtn>{" "}
                {t("auth.noAccountSuffix", { defaultValue: "to create one." })}
              </>
            )
          ) : undefined
        }
      />
      <RHFField
        name="password"
        label={t("auth.passwordLabel", { defaultValue: "Password" })}
        placeholder={t("auth.passwordPlaceholder", {
          defaultValue: "Enter your password",
        })}
        autoComplete="current-password"
        eye
        showPasswordLabel={t("auth.showPassword", {
          defaultValue: "Show password",
        })}
        hidePasswordLabel={t("auth.hidePassword", {
          defaultValue: "Hide password",
        })}
        invalid={errorMsg === INVALID}
        aside={
          <a
            className="sg-link"
            href={paths.auth.jwt["forget-password"]}
            onClick={() => {
              trackEvent(Events.forgotPasswordClicked, {
                [PropertyName.click]: true,
              });
            }}
          >
            {t("auth.forgotPassword", { defaultValue: "Forgot password?" })}
          </a>
        }
      />
      <RHFCheck
        name="rememberMe"
        label={t("auth.rememberMe", { defaultValue: "Remember me" })}
      />
      <Button
        type="submit"
        busy={isSubmitting}
        busyLabel={t("auth.loggingIn", { defaultValue: "Logging in" })}
      >
        {t("auth.logIn", { defaultValue: "Log in" })}
      </Button>
      {!marketplaceRefusal &&
        (selfHostedSignupClosed ? (
          <p className="sg-foot">
            {t("auth.needAccountInvite", {
              defaultValue:
                "Need an account? Ask your workspace admin for an invite.",
            })}
          </p>
        ) : (
          <p className="sg-foot">
            {t("auth.newToFutureAgi", { defaultValue: "New to Future AGI?" })}{" "}
            <LinkBtn to={paths.auth.jwt.register + search}>
              {t("auth.createAnAccount", { defaultValue: "Create an account" })}
            </LinkBtn>
          </p>
        ))}
    </>
  );

  // Accepting an invitation (token present but not yet failed)
  if (token && !inviteFailed) {
    return (
      <AuthSignalLayout
        mode="signup"
        stepKey="invite-wait"
        showLanguageSwitcher
      >
        <Wait
          title={t("auth.acceptingInvitation", {
            defaultValue: "Accepting your invitation",
          })}
          sub={t("auth.validatingInvite", {
            defaultValue: "Validating the invite link…",
          })}
        />
      </AuthSignalLayout>
    );
  }

  return (
    <AuthSignalLayout mode="login" legal stepKey="login" showLanguageSwitcher>
      <FormProvider methods={methods} onSubmit={onSubmit}>
        <div className="sg-body" style={{ animation: "none" }}>
          {renderForm}
        </div>
      </FormProvider>
    </AuthSignalLayout>
  );
}
