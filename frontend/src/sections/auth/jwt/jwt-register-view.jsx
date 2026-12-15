import React, { useState, useEffect, useCallback } from "react";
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
import { getSignupFieldErrors } from "src/utils/errorUtils";
import { isWorkEmail } from "src/utils/workEmail";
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
  WORK_ACCOUNT_SOCIAL_NOTICE,
  getOAuthDenial,
  rememberMarketplaceSignup,
  rememberSocialProvider,
  signInSearch,
} from "./social-signup";
import RecaptchaAlert, {
  RECAPTCHA_UNAVAILABLE_MESSAGE,
} from "./recaptcha-alert";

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

export default function JwtRegisterView() {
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
    isCloud: cloudMode,
    accountExists,
    publicSignupOpen,
    isSuccess: modeConfirmed,
  } = useDeploymentMode();
  const isOSS = modeConfirmed && ossMode;
  const requireWorkEmail = modeConfirmed && cloudMode;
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

  const RegisterSchema = Yup.object().shape({
    fullName: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required("Full name required"),
    email: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required("Email is required")
      .email("Email must be a valid email address")
      .test(
        "work-email",
        "Please sign up with your work email address",
        (value) => !requireWorkEmail || isWorkEmail(value),
      ),
    // OSS sets the password here at sign-up (name → email → password →
    // confirm, one screen). Cloud still sets it via an emailed link.
    password: isOSS
      ? Yup.string()
          .required("Password is required")
          .min(8, "Password must be at least 8 characters")
      : Yup.string().when("$registerSuccess", {
          is: true,
          then: (schema) => schema.required("Password is required"),
          otherwise: (schema) => schema.notRequired(),
        }),
    confirmPassword: isOSS
      ? Yup.string()
          .required("Please confirm your password")
          .oneOf([Yup.ref("password")], "Passwords do not match")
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
    const returnTo = safeInAppPath(new URLSearchParams(search).get("returnTo"));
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
    context: { registerSuccess },
  });

  const {
    handleSubmit,
    watch,
    setError,
    formState: { errors },
  } = methods;
  const email = watch("email");
  // Client rule or server refusal: either way the next step is the same.
  const workEmailRejected =
    errors.email?.type === "work-email" ||
    errors.email?.message === WORK_EMAIL_SERVER_MESSAGE;

  const handleSignup = async (data) => {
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
        response = await marketplaceRegister(
          onboarding_gcp_token
            ? endpoints.auth.gcpSignUp
            : endpoints.auth.awsSignUp,
          // Both marketplace endpoints reject unknown fields, so send only the
          // three they declare. company_name, recaptcha and allow_email are
          // meaningless here: the onboarding token is the proof of purchase.
          {
            onboarding_token: marketplaceToken,
            email: payload.email,
            full_name: payload.full_name,
          },
        );
      } else {
        response = await register(payload);
      }
      if (response?.result) {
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
          try {
            if (!response.result?.access) {
              throw new Error("signup response carried no access token");
            }
            await login({ status: 200, data: response.result });
            // Stops the auth guard re-firing the conversions sent above.
            localStorage.setItem("signupProvider", "email");

            if (response.result.new_org) {
              navigate(paths.auth.jwt.setup_org + search);
            } else {
              const returnTo = safeInAppPath(
                new URLSearchParams(search).get("returnTo"),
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

  const handleLogin = async (data) => {
    persistReturnTo();
    // Progress shows at once: reCAPTCHA can take seconds to load.
    setLoading(true);
    let token;
    try {
      token = await getRecaptchaToken("login");
    } catch (err) {
      setLoading(false);
      // This step's form has no place for an inline message.
      enqueueSnackbar({
        message: RECAPTCHA_UNAVAILABLE_MESSAGE,
        variant: "error",
      });
      return;
    }

    trackEvent(Events.loginClicked, {
      [PropertyName.status]: true,
    });
    try {
      setLoading(true);
      const response = await axios.post(endpoints.auth.login, {
        email: data.email,
        password: data.password,
        recaptcha_response: token,
      });
      if (response.status === 200) {
        await login(response);
        localStorage.setItem("signupProvider", "email");
        navigate(paths.auth.jwt.setup_org + search);
        trackEvent(Events.loginClicked, {
          [PropertyName.status]: true,
        });
      }
      setLoading(false);
    } catch (error) {
      clearPendingAuthMethod();
      setLoading(false);
      if (error?.detail === "User not found") {
        // setError("email", {message: "No account found with this email. Please sign up to create one.", type: "focus"}, { shouldFocus: true })
        setErrorMsg(
          "No account found with this email. Please sign up to create one",
        );
      } else if (error?.result?.error === "Invalid credentials") {
        // setError("password", {message: "Check your password and try again", type: "focus"}, { shouldFocus: true })
        setErrorMsg("Enter a valid Email and password combination");
      } else {
        setErrorMsg(
          typeof error === "string"
            ? error
            : error?.detail || error?.result?.error,
        );
      }
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Login failed (expected)", error);
      } else {
        logger.error("Login failed", error);
      }
    } finally {
      setLoading(false);
    }
  };

  const onSubmit = handleSubmit(
    async (data) => {
      markAuthMethodPending("email");
      (await registerSuccess) ? handleLogin(data) : handleSignup(data);
    },
    (formErrors) => {
      if (registerSuccess) return;
      // The work-email rule runs in the browser, before handleSignup.
      if (formErrors?.email?.type === "work-email") {
        trackSignupFailed(SIGNUP_FAILURE.workEmailRequired);
        return;
      }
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
        <h1 className="sg-title">Create your account</h1>
        <div className="sg-sub">
          {isOSS
            ? "Create an account on this server."
            : "Use your work email to get started."}
        </div>
      </div>
      <RegionSelect />
      {/* Self-hosted has no OAuth apps and no IdP, so social and SSO sign-up
          are hidden entirely — only local email/password auth works. */}
      {!isOSS && (
        <>
          {/* A Google Marketplace sign-up joins the purchasing organization
              and has no work-email rule, so the notice would be wrong. */}
          {requireWorkEmail && !onboarding_gcp_token && (
            <p className="sg-foot">{WORK_ACCOUNT_SOCIAL_NOTICE}</p>
          )}
          <div className={onboarding_gcp_token ? "sg-grid2" : "sg-grid3"}>
            <Provider
              icon={Ic.google(16)}
              label="Google"
              ariaLabel="Continue with Google"
              busy={socialLoading === "google"}
              disabled={!!socialLoading}
              onClick={() => handleServiceProvider("google")}
            />
            <Provider
              icon={Ic.github(16)}
              label="GitHub"
              ariaLabel="Continue with GitHub"
              busy={socialLoading === "github"}
              disabled={!!socialLoading}
              onClick={() => handleServiceProvider("github")}
            />
            {!onboarding_gcp_token && (
              <Provider
                icon={Ic.sso(16)}
                label="SSO"
                ariaLabel="Continue with SSO/SAML"
                disabled={!!socialLoading}
                onClick={handleSsoLogin}
              />
            )}
          </div>
          <Or />
        </>
      )}
      <RHFField
        name="fullName"
        label="Full name"
        placeholder="Jane Cooper"
        autoComplete="name"
      />
      <RHFField
        name="email"
        label={requireWorkEmail ? "Work email" : "Email address"}
        placeholder="you@company.com"
        autoComplete="email"
        help={
          isOSS ? undefined : "We’ll email you a password to finish signing up."
        }
        error={
          workEmailRejected ? (
            <>
              <span className="sg-help-line">{errors.email?.message}</span>
              <span className="sg-help-line">
                Personal addresses such as Gmail or Outlook can&apos;t be used
                to create an account. No work email?{" "}
                <a
                  className="sg-link"
                  href={CONTACT_US_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Contact us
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
            label="Set password"
            placeholder="Enter password"
            autoComplete="new-password"
            eye
            help="At least 8 characters."
          />
          <RHFField
            name="confirmPassword"
            label="Confirm password"
            placeholder="Re-enter password"
            autoComplete="new-password"
            eye
          />
        </>
      )}
      {!!errorMsg && (
        <Alert>
          {/* Own element, so the refusal text stays a whole match apart from
              the next-step line below it. */}
          <span className="sg-alert-line">{errorMsg}</span>
          {shownMarketplaceDenial && (
            <span className="sg-alert-line">
              {marketplaceNextStep(shownMarketplaceDenial)}
            </span>
          )}
          {/already exists/i.test(errorMsg) && (
            <>
              {" "}
              <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
                Log in instead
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
        busyLabel="Creating account"
      >
        Create account
      </Button>
      {/* The sign-in link leaves a Google Marketplace onboarding token
          behind, so leaving this page for it is never silent. */}
      {onboarding_gcp_token && (
        <p className="sg-foot">{MARKETPLACE_SIGN_IN_NOTICE}</p>
      )}
      <p className="sg-foot">
        Already have an account?{" "}
        <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
          Log in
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
      >
        <FormProvider methods={methods} onSubmit={onSubmit}>
          <div className="sg-body" style={{ animation: "none" }}>
            {registerSuccess ? (
              <PasswordSentView
                email={email}
                isSubmitting={loading}
                errorMsg={errorMsg}
                setRegisterSuccess={setRegisterSuccess}
              />
            ) : selfHostedSignupClosed ? (
              <>
                <Head
                  title="Sign-up is closed"
                  sub="This self-hosted workspace already has an administrator. Ask your workspace admin for an invite or sign in with an existing account."
                />
                <p className="sg-foot">
                  Already have an account?{" "}
                  <LinkBtn to={paths.auth.jwt.login + signInSearch(search)}>
                    Log in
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
