import React, { useState, useEffect, useCallback, useRef } from "react";
import {
  clearAWSOnboardingAttempt,
  prepareAWSOnboarding,
} from "src/auth/aws-onboarding";
import {
  clearPendingAuthMethod,
  markAuthMethodPending,
} from "src/auth/last-auth-method";
import * as Yup from "yup";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import { useNavigate, useLocation } from "react-router-dom";
import { paths } from "src/routes/paths";
import { useAuthContext } from "src/auth/hooks";
import { enqueueSnackbar } from "src/components/snackbar";
import axios, { endpoints } from "src/utils/axios";
import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";
// Ad-platform signup conversions are disabled; Google Analytics loads from
// src/utils/googleAnalytics.js. To restore them, uncomment these imports and
// the calls below (see src/utils/googleAds.js).
// import { trackSignupConversion } from "src/utils/googleAds";
// import { trackRedditSignup } from "src/utils/redditAds";
// import { trackTwitterSignup } from "src/utils/twitterAds";
import FormProvider from "src/components/hook-form";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import { GOOGLE_SITE_KEY } from "src/config-global";
import PasswordSentView from "./password-sent-view";
import logger from "src/utils/logger";
import RegionSelect from "src/components/RegionSelect";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Head,
  Ic,
  LinkBtn,
  Or,
  Provider,
  RHFField,
} from "src/sections/auth/signal/parts";
import { redirectHostForLog } from "./sso-redirect";
import { isValidUtm } from "src/utils/utmUtils";
import { safeInAppPath } from "src/utils/safeInAppPath";
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";
import { getSignupFieldErrors } from "src/utils/errorUtils";
import { signupFailure } from "src/utils/authOutcomeEvents";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import {
  CONTACT_US_URL,
  MARKETPLACE_OTHER_ACCOUNT_NOTICE,
  MARKETPLACE_RESUME_NOTICE,
  MARKETPLACE_SIGN_IN_NOTICE,
  MARKETPLACE_UNVERIFIED_NOTICE,
  OAUTH_DENIAL,
  getOAuthDenial,
  rememberMarketplaceSignup,
  rememberSocialProvider,
  signInSearch,
} from "./social-signup";
import { leaveNoticeForLogin } from "./password-success-notice";
import RecaptchaAlert from "./recaptcha-alert";
import { useAuthTranslate } from "src/locales/use-locales";

// Why a sign-up submit did not go through. Sent with no email, name or
// server text.
const SIGNUP_FAILURE = {
  recaptchaFailed: "recaptcha_failed",
  workEmailRequired: "work_email_required",
  validationError: "validation_error",
  rateLimited: "rate_limited",
  signupClosed: "signup_closed",
  networkError: "network_error",
  serverError: "server_error",
};

// Fixed texts of the sign-up endpoint (futureagi/accounts/views/signup.py and
// accounts/utils.py), used only to tell these refusals apart.
const RECAPTCHA_REJECTED_MESSAGE = "reCAPTCHA verification failed";
const WORK_EMAIL_SERVER_MESSAGE =
  "Please sign up with your work email address.";
const SIGNUP_NETWORK_ERROR_MESSAGE =
  "Unable to reach the server. Check your connection and try again.";
const SIGNUP_GENERIC_ERROR_MESSAGE =
  "Unable to create your account right now. Please try again.";

const SIGNUP_RATE_LIMIT_CODES = new Set([
  "SIGNUP_IP_RATE_LIMITED",
  "SIGNUP_DOMAIN_RATE_LIMITED",
]);

const trackSignupFailed = (reason, statusCode, field) => {
  const includeStatus =
    (reason === SIGNUP_FAILURE.serverError ||
      reason === SIGNUP_FAILURE.rateLimited ||
      reason === SIGNUP_FAILURE.signupClosed) &&
    Number.isFinite(statusCode);
  trackEvent(Events.signupSubmitFailed, {
    reason,
    ...(includeStatus ? { [PropertyName.status]: statusCode } : {}),
    ...(reason === SIGNUP_FAILURE.validationError && field ? { field } : {}),
  });
};

const isNetworkSignupError = (error) =>
  Boolean(
    error &&
      typeof error === "object" &&
      (error.transportCode === "ERR_NETWORK" ||
        error.transportCode === "ECONNABORTED" ||
        error.transportCode === "ETIMEDOUT" ||
        (!Number.isFinite(error.statusCode) &&
          !error.error &&
          !error.detail &&
          !error.result)),
  );

const resolveSignupErrorMessage = (error) => {
  if (typeof error === "string") {
    const trimmed = error.trim();
    return trimmed && !/<[a-z][\s\S]*>/i.test(trimmed)
      ? trimmed
      : SIGNUP_GENERIC_ERROR_MESSAGE;
  }
  if (isNetworkSignupError(error)) {
    return SIGNUP_NETWORK_ERROR_MESSAGE;
  }
  const candidates = [
    error?.error,
    error?.detail,
    typeof error?.result === "string" ? error.result : error?.result?.error,
    error?.message,
  ];
  const matched = candidates.find(
    (value) =>
      typeof value === "string" &&
      value.trim().length > 0 &&
      !/<[a-z][\s\S]*>/i.test(value),
  );
  return matched ? matched.trim() : SIGNUP_GENERIC_ERROR_MESSAGE;
};

const isRecaptchaRejection = (error) =>
  error?.statusCode === 400 &&
  [error?.error, error?.result].includes(RECAPTCHA_REJECTED_MESSAGE);

// Refusals tied to the account that was used, so finishing the Marketplace
// sign-up needs a different one.
const OTHER_ACCOUNT_DENIALS = new Set([
  OAUTH_DENIAL.accountExists,
  OAUTH_DENIAL.accountInactive,
  OAUTH_DENIAL.accountAmbiguous,
]);

// The next step for a refused Marketplace sign-up. An unverified address must
// be verified before the same account can finish it; any other refusal can be
// tried again as it was.
const marketplaceNextStep = (kind) => {
  if (OTHER_ACCOUNT_DENIALS.has(kind)) return MARKETPLACE_OTHER_ACCOUNT_NOTICE;
  if (kind === OAUTH_DENIAL.emailUnverified) {
    return MARKETPLACE_UNVERIFIED_NOTICE;
  }
  return MARKETPLACE_RESUME_NOTICE;
};

// A refused Google Marketplace sign-up comes back to this page with its
// onboarding token while the sign-up can still finish here. No other refusal
// is shown on this page.
const readMarketplaceDenial = () => {
  const params = new URLSearchParams(window.location.search);
  return params.get("onboarding_gcp_token") ? getOAuthDenial(params) : null;
};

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

const REGISTER_ERROR_TRANSLATION_KEYS = {
  [SIGNUP_NETWORK_ERROR_MESSAGE]: "auth.signupNetworkError",
  [SIGNUP_GENERIC_ERROR_MESSAGE]: "auth.signupGenericError",
};

const MARKETPLACE_NOTICE_TRANSLATION_KEYS = {
  [MARKETPLACE_RESUME_NOTICE]: "auth.marketplaceResumeNotice",
  [MARKETPLACE_OTHER_ACCOUNT_NOTICE]: "auth.marketplaceOtherAccountNotice",
  [MARKETPLACE_UNVERIFIED_NOTICE]: "auth.marketplaceUnverifiedNotice",
};

export default function JwtRegisterView() {
  const { t } = useAuthTranslate();
  const { register, login, marketplaceRegister } = useAuthContext();
  const [marketplaceDenial] = useState(readMarketplaceDenial);
  const [errorMsg, setErrorMsg] = useState(marketplaceDenial?.message || "");
  const [registerSuccess, setRegisterSuccess] = useState(false);
  // reCAPTCHA failed to load or the server rejected its token.
  const [recaptchaFailed, setRecaptchaFailed] = useState(false);
  // Confirmed read only: the hook falls back to "oss" when deployment-info
  // errors, and a cloud user must never be shown the password fields.
  const {
    isOSS: ossMode,
    accountExists,
    publicSignupOpen,
    oauthProviders = { google: true, github: true },
    isSuccess: modeConfirmed,
  } = useDeploymentMode();
  const isOSS = modeConfirmed && ossMode;
  const postLoginPath = usePostLoginPath();
  const navigate = useNavigate();
  const { search } = useLocation();
  const [loading, setLoading] = useState(false);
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
  const queryParams = new URLSearchParams(location.search);
  const onboarding_token = queryParams.get("onboarding_token");
  const onboarding_gcp_token = queryParams.get("onboarding_gcp_token");
  const awsExchangeFailedCodeRef = useRef(null);

  useEffect(() => {
    if (!onboarding_token || onboarding_gcp_token) return undefined;
    let active = true;
    awsExchangeFailedCodeRef.current = null;
    prepareAWSOnboarding(onboarding_token).catch(() => {
      if (active) {
        awsExchangeFailedCodeRef.current = onboarding_token;
      }
    });
    return () => {
      active = false;
    };
  }, [onboarding_token, onboarding_gcp_token]);
  const selfHostedSignupClosed =
    isOSS &&
    accountExists &&
    !publicSignupOpen &&
    !onboarding_token &&
    !onboarding_gcp_token;
  // The banner offers the Marketplace next step only while it shows the
  // refusal itself.
  const shownMarketplaceDenial =
    marketplaceDenial && errorMsg === marketplaceDenial.message
      ? marketplaceDenial.kind
      : null;

  const translateRegisterError = (msg) => {
    if (!msg) return msg;
    if (
      shownMarketplaceDenial &&
      OAUTH_DENIAL_TRANSLATION_KEYS[shownMarketplaceDenial]
    ) {
      return t(OAUTH_DENIAL_TRANSLATION_KEYS[shownMarketplaceDenial], {
        defaultValue: msg,
      });
    }
    if (Object.hasOwn(REGISTER_ERROR_TRANSLATION_KEYS, msg)) {
      return t(REGISTER_ERROR_TRANSLATION_KEYS[msg], { defaultValue: msg });
    }
    return msg;
  };

  const translateMarketplaceStep = (kind) => {
    const fallback = marketplaceNextStep(kind);
    const key = MARKETPLACE_NOTICE_TRANSLATION_KEYS[fallback];
    return key ? t(key, { defaultValue: fallback }) : fallback;
  };

  const RegisterSchema = Yup.object().shape({
    fullName: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required(
        t("auth.fullNameRequired", { defaultValue: "Full name required" }),
      ),
    email: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required(t("auth.emailRequired", { defaultValue: "Email is required" }))
      .email(
        t("auth.emailInvalid", {
          defaultValue: "Email must be a valid email address",
        }),
      ),
    // OSS sets the password here at sign-up (name → email → password →
    // confirm, one screen). Cloud still sets it via an emailed link.
    password: isOSS
      ? Yup.string()
          .required(
            t("auth.passwordRequired", { defaultValue: "Password is required" }),
          )
          .min(
            8,
            t("auth.passwordMinLength", {
              defaultValue: "Password must be at least 8 characters",
            }),
          )
      : Yup.string().notRequired(),
    confirmPassword: isOSS
      ? Yup.string()
          .required(
            t("auth.confirmPasswordRequired", {
              defaultValue: "Please confirm your password",
            }),
          )
          .oneOf(
            [Yup.ref("password")],
            t("auth.passwordsDoNotMatch", {
              defaultValue: "Passwords do not match",
            }),
          )
      : Yup.string().notRequired(),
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

  // Persist returnTo on an auth action so it survives flows that drop the
  // URL param (OAuth / SSO round-trip, register → setup-org).
  const persistReturnTo = () => {
    const returnTo = resolvePostLoginTarget(
      new URLSearchParams(search).get("returnTo"),
      { isOSS: ossMode },
    );
    if (returnTo) {
      localStorage.setItem("redirectUrl", returnTo);
    }
  };

  const handleSsoLogin = () => {
    persistReturnTo();
    markAuthMethodPending("sso");
    // Navigate to SSO login page
    navigate(paths.auth.jwt.sso);
  };
  const defaultValues = {
    fullName: "",
    email: "",
    password: "",
    confirmPassword: "",
  };

  const methods = useForm({
    resolver: yupResolver(RegisterSchema),
    defaultValues,
  });

  const {
    handleSubmit,
    watch,
    setError,
    formState: { errors },
  } = methods;
  const email = watch("email");
  // Client rule or server refusal: either way the next step is the same.
  const workEmailRejected = errors.email?.message === WORK_EMAIL_SERVER_MESSAGE;

  const handleSignup = async (data) => {
    let method = "email";
    if (onboarding_gcp_token) method = "gcp_marketplace";
    else if (onboarding_token) method = "aws_marketplace";
    trackEvent(Events.signupSubmitted, { method });
    persistReturnTo();
    setErrorMsg("");
    setRecaptchaFailed(false);
    // Progress shows at once: reCAPTCHA can take seconds to load.
    setLoading(true);
    // Cloud sign-up always sends a proof. A self-hosted install sends one when
    // it has a site key configured, and signs up without one otherwise.
    let token = "";
    if (!isOSS || GOOGLE_SITE_KEY) {
      try {
        token = await getRecaptchaToken("signup");
      } catch (err) {
        trackEvent(Events.signupFailed, {
          reason_code: "recaptcha_failed",
          status_code: 0,
        });
        setLoading(false);
        setRecaptchaFailed(true);
        trackSignupFailed(SIGNUP_FAILURE.recaptchaFailed);
        return;
      }
    }
    try {
      const payload = {
        email: data?.email,
        full_name: data?.fullName,
        company_name: "",
        recaptcha_response: token,
        allow_email: true,
        // OSS: password chosen on this screen, no emailed set-password link.
        ...(isOSS ? { password: data?.password } : {}),
      };
      let response;
      const marketplaceToken = onboarding_gcp_token || onboarding_token;
      if (marketplaceToken) {
        let submittedMarketplaceToken = marketplaceToken;
        if (onboarding_token && !onboarding_gcp_token) {
          if (awsExchangeFailedCodeRef.current !== onboarding_token) {
            try {
              submittedMarketplaceToken =
                await prepareAWSOnboarding(onboarding_token);
            } catch {
              awsExchangeFailedCodeRef.current = onboarding_token;
              submittedMarketplaceToken = onboarding_token;
            }
          }
        }
        response = await marketplaceRegister(
          onboarding_gcp_token
            ? endpoints.auth.gcpSignUp
            : endpoints.auth.awsSignUp,
          // Both marketplace endpoints reject unknown fields, so send only the
          // three they declare. company_name, recaptcha and allow_email are
          // meaningless here: the onboarding token is the proof of purchase.
          {
            onboarding_token: submittedMarketplaceToken,
            email: payload.email,
            full_name: payload.full_name,
          },
        );
      } else {
        response = await register(payload);
      }
      if (response?.result) {
        if (onboarding_token && !onboarding_gcp_token) {
          clearAWSOnboardingAttempt(onboarding_token);
        }
        if (!isOSS) {
          // Cloud: the password is set via an emailed link.
          enqueueSnackbar({
            variant: "success",
            message:
              response?.result?.message ||
              "Thanks for registering! Please check your email.",
            autoHideDuration: 3000,
          });
          setRegisterSuccess(true);
        }
        trackEvent(Events.newUserSignUp, {
          [PropertyName.method]: "email",
          [PropertyName.email]: data.email,
          [PropertyName.name]: data.fullName,
        });
        // Disabled ad-platform signup conversions (see the imports above):
        // if (typeof window.gtag === "function") {
        //   trackSignupConversion({
        //     email: data.email,
        //     method: "email",
        //     userId: response?.result?.user_id,
        //   });
        // }
        // if (typeof window.rdt === "function") {
        //   trackRedditSignup({
        //     email: data.email,
        //     userId: response?.result?.user_id,
        //   });
        // }
        // trackTwitterSignup({
        //   email: data.email,
        //   method: "email",
        //   userId: response?.result?.user_id,
        // });

        if (isOSS) {
          if (!response.result?.access) {
            // Not the first account: the answer carries no session, and does
            // not say whether an account was made.
            leaveNoticeForLogin("signup", enqueueSnackbar);
            navigate(paths.auth.jwt.login + search);
            setLoading(false);
            return;
          }
          try {
            await login({ status: 200, data: response.result });
            // Stops the auth guard re-firing the conversions sent above.
            localStorage.setItem("signupProvider", "email");

            if (response.result.new_org) {
              navigate(paths.auth.jwt.setup_org + search);
            } else {
              const returnTo = resolvePostLoginTarget(
                new URLSearchParams(search).get("returnTo"),
                { isOSS: ossMode },
              );
              if (returnTo) localStorage.setItem("initial-render", "done");
              navigate(returnTo || postLoginPath);
              localStorage.removeItem("redirectUrl");
            }
          } catch (loginErr) {
            logger.info("OSS auto-login after signup failed", loginErr);
            enqueueSnackbar({
              variant: "info",
              message: "Account created. Please sign in to continue.",
              autoHideDuration: 4000,
            });
            navigate(paths.auth.jwt.login + search);
          }
          setLoading(false);
          return;
        }
      } else {
        trackSignupFailed(SIGNUP_FAILURE.serverError);
        setErrorMsg(SIGNUP_GENERIC_ERROR_MESSAGE);
      }
      setLoading(false);
    } catch (error) {
      trackEvent(Events.signupFailed, signupFailure(error));
      clearPendingAuthMethod();
      setLoading(false);
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Registration Error (expected)", error);
      } else {
        logger.error("Registration Error:", error);
      }
      if (isRecaptchaRejection(error)) {
        setRecaptchaFailed(true);
        trackSignupFailed(SIGNUP_FAILURE.recaptchaFailed);
        return;
      }
      const signupErrors = getSignupFieldErrors(error);
      if (signupErrors) {
        const workEmail = signupErrors.fields.some(
          ({ name, message }) =>
            name === "email" && message === WORK_EMAIL_SERVER_MESSAGE,
        );
        trackSignupFailed(
          workEmail
            ? SIGNUP_FAILURE.workEmailRequired
            : SIGNUP_FAILURE.validationError,
          error?.statusCode,
          workEmail ? undefined : signupErrors.fields[0]?.name,
        );
        signupErrors.fields.forEach(({ name, message }) =>
          setError(name, { type: "server", message }, { shouldFocus: true }),
        );
        setErrorMsg(
          signupErrors.message ||
            (signupErrors.fields.length === 0
              ? SIGNUP_GENERIC_ERROR_MESSAGE
              : ""),
        );
        return;
      }

      const errorCode = error?.result?.error_code || error?.code;
      if (
        error?.statusCode === 429 ||
        SIGNUP_RATE_LIMIT_CODES.has(errorCode)
      ) {
        trackSignupFailed(SIGNUP_FAILURE.rateLimited, error?.statusCode);
      } else if (errorCode === "SIGNUP_CLOSED") {
        trackSignupFailed(SIGNUP_FAILURE.signupClosed, error?.statusCode);
      } else if (isNetworkSignupError(error)) {
        trackSignupFailed(SIGNUP_FAILURE.networkError);
      } else {
        trackSignupFailed(SIGNUP_FAILURE.serverError, error?.statusCode);
      }
      setErrorMsg(resolveSignupErrorMessage(error));
    } finally {
      setLoading(false);
    }
  };

  const onSubmit = handleSubmit(
    async (data) => {
      if (registerSuccess) return;
      markAuthMethodPending("email");
      await handleSignup(data);
    },
    (formErrors) => {
      if (registerSuccess) return;
      const firstField = Object.keys(formErrors || {})[0];
      if (firstField) {
        trackSignupFailed(
          SIGNUP_FAILURE.validationError,
          undefined,
          firstField,
        );
      }
    },
  );

  const handleServiceProvider = async (provider) => {
    if (socialLoading) return;
    setSocialLoading(provider);
    persistReturnTo();
    markAuthMethodPending(provider);
    trackEvent(Events.ssoSignupClicked, {
      [PropertyName.mode]: provider,
    });
    try {
      // withCredentials keeps the cookie that ties the provider's callback to
      // this browser.
      const response = await axios.get(
        endpoints.auth.service(provider, onboarding_gcp_token),
        { withCredentials: true },
      );
      // The URL's query carries the sign-in's state, so log the host only.
      logger.debug("Service provider response:", {
        provider,
        host: redirectHostForLog(response.data?.result?.url),
      });
      localStorage.setItem("signupProvider", provider);

      if (response.data?.result?.url) {
        // A retry from the login page cannot send the Marketplace token, so a
        // Marketplace sign-up leaves no provider to retry; it leaves only the
        // fact that a Marketplace sign-up started, never the token.
        if (onboarding_gcp_token) {
          rememberMarketplaceSignup();
        } else {
          rememberSocialProvider(provider);
        }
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

  const renderForm = (
    <>
      <div>
        <h1 className="sg-title">
          {t("auth.registerTitle", { defaultValue: "Create your account" })}
        </h1>
        <div className="sg-sub">
          {isOSS
            ? t("auth.registerSubtitleOss", {
                defaultValue: "Create an account on this server.",
              })
            : t("auth.registerSubtitle", {
                defaultValue: "Use your email to get started.",
              })}
        </div>
      </div>
      <RegionSelect />
      {/* Self-hosted has no OAuth apps and no IdP, so social and SSO sign-up
          are hidden entirely — only local email/password auth works. */}
      {!isOSS &&
        (oauthProviders.google ||
          oauthProviders.github ||
          !onboarding_gcp_token) && (
          <>
            <div
              className={(() => {
                const count =
                  (oauthProviders.google ? 1 : 0) +
                  (oauthProviders.github ? 1 : 0) +
                  (onboarding_gcp_token ? 0 : 1);
                if (count === 3) return "sg-grid3";
                return count > 1 ? "sg-grid2" : undefined;
              })()}
            >
              {oauthProviders.google && (
                <Provider
                  icon={Ic.google(16)}
                  label="Google"
                  ariaLabel={t("auth.continueWithGoogle", {
                    defaultValue: "Continue with Google",
                  })}
                  busy={socialLoading === "google"}
                  disabled={!!socialLoading}
                  onClick={() => handleServiceProvider("google")}
                />
              )}
              {oauthProviders.github && (
                <Provider
                  icon={Ic.github(16)}
                  label="GitHub"
                  ariaLabel={t("auth.continueWithGithub", {
                    defaultValue: "Continue with GitHub",
                  })}
                  busy={socialLoading === "github"}
                  disabled={!!socialLoading}
                  onClick={() => handleServiceProvider("github")}
                />
              )}
              {!onboarding_gcp_token && (
                <Provider
                  icon={Ic.sso(16)}
                  label="SSO"
                  ariaLabel={t("auth.continueWithSso", {
                    defaultValue: "Continue with SSO/SAML",
                  })}
                  disabled={!!socialLoading}
                  onClick={handleSsoLogin}
                />
              )}
            </div>
            <Or label={t("auth.or", { defaultValue: "or" })} />
          </>
        )}
      <RHFField
        name="fullName"
        label={t("auth.fullNameLabel", { defaultValue: "Full name" })}
        placeholder={t("auth.fullNamePlaceholder", {
          defaultValue: "Jane Cooper",
        })}
        autoComplete="name"
      />
      <RHFField
        name="email"
        label={t("auth.emailLabel", { defaultValue: "Email address" })}
        placeholder={t("auth.emailPlaceholder", {
          defaultValue: "you@company.com",
        })}
        autoComplete="email"
        help={
          isOSS
            ? undefined
            : t("auth.emailPasswordHelp", {
                defaultValue: "We’ll email you a link to set your password.",
              })
        }
        error={
          workEmailRejected ? (
            <>
              <span className="sg-help-line">{errors.email?.message}</span>
              <span className="sg-help-line">
                {t("auth.workEmailNoticePrefix", {
                  defaultValue:
                    "Personal addresses such as Gmail or Outlook can't be used to create an account. No work email?",
                })}{" "}
                <a
                  className="sg-link"
                  href={CONTACT_US_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {t("auth.contactUs", { defaultValue: "Contact us" })}
                </a>
                .
              </span>
            </>
          ) : undefined
        }
      />
      {isOSS && (
        <>
          <RHFField
            name="password"
            label={t("auth.setPasswordLabel", { defaultValue: "Set password" })}
            placeholder={t("auth.setPasswordPlaceholder", {
              defaultValue: "Enter password",
            })}
            autoComplete="new-password"
            eye
            showPasswordLabel={t("auth.showPassword", {
              defaultValue: "Show password",
            })}
            hidePasswordLabel={t("auth.hidePassword", {
              defaultValue: "Hide password",
            })}
            help={t("auth.passwordMinLengthHelp", {
              defaultValue: "At least 8 characters.",
            })}
          />
          <RHFField
            name="confirmPassword"
            label={t("auth.confirmPasswordLabel", {
              defaultValue: "Confirm password",
            })}
            placeholder={t("auth.confirmPasswordPlaceholder", {
              defaultValue: "Re-enter password",
            })}
            autoComplete="new-password"
            eye
            showPasswordLabel={t("auth.showPassword", {
              defaultValue: "Show password",
            })}
            hidePasswordLabel={t("auth.hidePassword", {
              defaultValue: "Hide password",
            })}
          />
        </>
      )}
      {!!errorMsg && (
        <Alert>
          {/* Own element, so the refusal text stays a whole match apart from
              the next-step line below it. */}
          <span className="sg-alert-line">
            {translateRegisterError(errorMsg)}
          </span>
          {shownMarketplaceDenial && (
            <span className="sg-alert-line">
              {translateMarketplaceStep(shownMarketplaceDenial)}
            </span>
          )}
          {/already exists/i.test(errorMsg) && (
            <>
              {" "}
              <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
                {t("auth.logInInstead", { defaultValue: "Log in instead" })}
              </LinkBtn>
            </>
          )}
        </Alert>
      )}
      {recaptchaFailed && (
        <RecaptchaAlert onRetry={onSubmit} disabled={loading} />
      )}
      <Button
        type="submit"
        disabled={registerSuccess}
        busy={loading}
        busyLabel={t("auth.creatingAccount", {
          defaultValue: "Creating account",
        })}
      >
        {t("auth.createAccount", { defaultValue: "Create account" })}
      </Button>
      {/* The sign-in link leaves a Google Marketplace onboarding token
          behind, so leaving this page for it is never silent. */}
      {onboarding_gcp_token && (
        <p className="sg-foot">
          {t("auth.marketplaceSignInNotice", {
            defaultValue: MARKETPLACE_SIGN_IN_NOTICE,
          })}
        </p>
      )}
      <p className="sg-foot">
        {t("auth.alreadyHaveAccount", {
          defaultValue: "Already have an account?",
        })}{" "}
        <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
          {t("auth.logIn", { defaultValue: "Log in" })}
        </LinkBtn>
      </p>
    </>
  );

  return (
    // Session replay masks text and input values inside this root.
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      <AuthSignalLayout
        mode="signup"
        // Self-hosted sign-up follows the wide setup cards; same width, no jump.
        wide={isOSS}
        legal={!registerSuccess}
        stepKey={registerSuccess ? "sent" : "form"}
        showLanguageSwitcher
      >
        <FormProvider methods={methods} onSubmit={onSubmit}>
          <div className="sg-body" style={{ animation: "none" }}>
            {registerSuccess ? (
              <PasswordSentView
                email={email}
                setRegisterSuccess={setRegisterSuccess}
              />
            ) : selfHostedSignupClosed ? (
              <>
                <Head
                  title={t("auth.signupClosedTitle", {
                    defaultValue: "Sign-up is closed",
                  })}
                  sub={t("auth.signupClosedSub", {
                    defaultValue:
                      "This self-hosted workspace already has an administrator. Ask your workspace admin for an invite or sign in with an existing account.",
                  })}
                />
                <p className="sg-foot">
                  {t("auth.alreadyHaveAccount", {
                    defaultValue: "Already have an account?",
                  })}{" "}
                  <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
                    {t("auth.logIn", { defaultValue: "Log in" })}
                  </LinkBtn>
                </p>
              </>
            ) : (
              renderForm
            )}
          </div>
        </FormProvider>
      </AuthSignalLayout>
    </div>
  );
}
