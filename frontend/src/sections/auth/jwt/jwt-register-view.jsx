import React, { useState, useEffect, useCallback } from "react";
import * as Yup from "yup";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import Link from "@mui/material/Link";
import Alert from "@mui/material/Alert";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import Divider from "@mui/material/Divider";
import { Box, Button, IconButton, InputAdornment } from "@mui/material";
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
import Iconify from "src/components/iconify";
import FormProvider, { RHFTextField } from "src/components/hook-form";
import "./register.css";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import { GOOGLE_SITE_KEY } from "src/config-global";
import PasswordSentView from "./password-sent-view";
import { useBoolean } from "src/hooks/use-boolean";
import logger from "src/utils/logger";
import SvgColor from "src/components/svg-color";
import { RouterLink } from "src/routes/components";
import RegionSelect from "src/components/RegionSelect";
import RightSectionAuth from "./RightSectionAuth";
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
import RecaptchaAlert, { RECAPTCHA_UNAVAILABLE_MESSAGE } from "./recaptcha-alert";

// Why a sign-up submit did not go through. Sent with no email, name or
// server text.
const SIGNUP_FAILURE = {
  recaptchaFailed: "recaptcha_failed",
  workEmailRequired: "work_email_required",
  serverError: "server_error",
};

// Fixed texts of the sign-up endpoint (futureagi/accounts/views/signup.py and
// accounts/utils.py), used only to tell these refusals apart.
const RECAPTCHA_REJECTED_MESSAGE = "reCAPTCHA verification failed";
const WORK_EMAIL_SERVER_MESSAGE =
  "Please sign up with your work email address.";

const trackSignupFailed = (reason, statusCode) => {
  trackEvent(Events.signupSubmitFailed, {
    reason,
    ...(reason === SIGNUP_FAILURE.serverError && Number.isFinite(statusCode)
      ? { [PropertyName.status]: statusCode }
      : {}),
  });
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
    isSuccess: modeConfirmed,
  } = useDeploymentMode();
  const isOSS = modeConfirmed && ossMode;
  const requireWorkEmail = modeConfirmed && cloudMode;
  const postLoginPath = usePostLoginPath();
  const password = useBoolean();
  const confirmPassword = useBoolean();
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
  // The banner offers the Marketplace next step only while it shows the
  // refusal itself.
  const shownMarketplaceDenial =
    marketplaceDenial && errorMsg === marketplaceDenial.message
      ? marketplaceDenial.kind
      : null;

  const RegisterSchema = Yup.object().shape({
    fullName: Yup.string().required("Full name required"),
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
    const returnTo = safeInAppPath(
      new URLSearchParams(search).get("returnTo"),
    );
    if (returnTo) {
      localStorage.setItem("redirectUrl", returnTo);
    }
  };

  const handleSsoLogin = () => {
    persistReturnTo();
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
      }
      setLoading(false);
    } catch (error) {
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
            : SIGNUP_FAILURE.serverError,
          error?.statusCode,
        );
        signupErrors.fields.forEach(({ name, message }) =>
          setError(name, { type: "server", message }, { shouldFocus: true }),
        );
        setErrorMsg(signupErrors.message);
        return;
      }

      trackSignupFailed(SIGNUP_FAILURE.serverError, error?.statusCode);
      setErrorMsg(
        typeof error === "string"
          ? error
          : error.error ||
              error.detail ||
              // An object `result` would throw inside the Alert.
              (typeof error.result === "string"
                ? error.result
                : error.result?.error),
      );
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
      (await registerSuccess) ? handleLogin(data) : handleSignup(data);
    },
    (formErrors) => {
      // The work-email rule runs in the browser, before handleSignup.
      if (!registerSuccess && formErrors?.email?.type === "work-email") {
        trackSignupFailed(SIGNUP_FAILURE.workEmailRequired);
      }
    },
  );

  const handleServiceProvider = async (provider) => {
    if (socialLoading) return;
    setSocialLoading(provider);
    persistReturnTo();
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
        setSocialLoading("");
        logger.error("Missing URL in response:", response.data);
        enqueueSnackbar("Invalid response from authentication service", {
          variant: "error",
        });
      }
    } catch (error) {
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

  const renderHead = (
    <Stack>
      <Typography
        fontWeight={"fontWeightSemiBold"}
        sx={{
          fontSize: "24px",
          color: "text.primary",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        Create an account
      </Typography>
      <Typography
        fontWeight={"fontWeightSemiBold"}
        sx={{
          fontSize: "24px",
          color: "text.secondary",
          maxWidth: "440px",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        Start your journey with us
      </Typography>
    </Stack>
  );

  const renderForm = (
    <Stack spacing={2} maxWidth={"440px"}>
      <RegionSelect />
      <RHFTextField
        placeholder="Enter fullname"
        size="medium"
        name="fullName"
        label="Full Name"
      />
      <RHFTextField
        placeholder="Enter Email address"
        size="medium"
        name="email"
        label={requireWorkEmail ? "Business Email ID" : "Email ID"}
      />
      {workEmailRejected && (
        <Typography
          variant="body2"
          sx={{ color: "text.secondary", marginTop: -1 }}
        >
          Personal addresses such as Gmail or Outlook can&apos;t be used to
          create an account. No work email?{" "}
          <Link href={CONTACT_US_URL} target="_blank" rel="noopener noreferrer">
            Contact us
          </Link>
          .
        </Typography>
      )}
      {isOSS && (
        <>
          <RHFTextField
            placeholder="Enter password"
            size="medium"
            name="password"
            label="Set Password"
            type={password.value ? "text" : "password"}
            autoComplete="new-password"
            sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
            InputProps={{
              endAdornment: (
                <InputAdornment position="end">
                  <IconButton onClick={password.onToggle} edge="end">
                    <Iconify
                      icon={
                        password.value
                          ? "solar:eye-bold"
                          : "solar:eye-closed-bold"
                      }
                    />
                  </IconButton>
                </InputAdornment>
              ),
            }}
          />
          <RHFTextField
            placeholder="Re-enter password"
            size="medium"
            name="confirmPassword"
            label="Confirm Password"
            type={confirmPassword.value ? "text" : "password"}
            autoComplete="new-password"
            sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
            InputProps={{
              endAdornment: (
                <InputAdornment position="end">
                  <IconButton onClick={confirmPassword.onToggle} edge="end">
                    <Iconify
                      icon={
                        confirmPassword.value
                          ? "solar:eye-bold"
                          : "solar:eye-closed-bold"
                      }
                    />
                  </IconButton>
                </InputAdornment>
              ),
            }}
          />
        </>
      )}
      {!!errorMsg && (
        <Alert
          icon={
            <Iconify
              icon="solar:danger-triangle-linear"
              color="status.danger.fg"
            />
          }
          severity="error"
        >
          {/* Own element, so the refusal text stays a whole match apart from
              the next-step line below it. */}
          <Box>{errorMsg}</Box>
          {shownMarketplaceDenial && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              {marketplaceNextStep(shownMarketplaceDenial)}
            </Typography>
          )}
        </Alert>
      )}
      {recaptchaFailed && (
        <RecaptchaAlert onRetry={onSubmit} disabled={loading} />
      )}

      <LoadingButton
        size="large"
        disabled={registerSuccess}
        fullWidth
        color="primary"
        type="submit"
        variant="contained"
        loading={loading}
      >
        Continue
      </LoadingButton>
      <Typography
        fontWeight={"fontWeightRegular"}
        sx={{
          fontSize: "12px",
          paddingX: "10px",
          lineHeight: "24px",
          textAlign: "center",
          marginTop: -2,
          color: "text.secondary",
        }}
      >
        By clicking continue, you agree to our
        <Link
          href="https://futureagi.com/terms"
          target="_blank"
          sx={{ cursor: "pointer" }}
        >
          {" "}
          Terms of Service
        </Link>{" "}
        and
        <Link
          href="https://futureagi.com/privacy"
          target="_blank"
          sx={{ cursor: "pointer" }}
        >
          {" "}
          Privacy Policy
        </Link>
        .
      </Typography>
      {/* {registerSuccess && (
        <Alert severity="success" sx={{ textAlign: "center", display: "flex", justifyContent: "center" }} icon={false}>
          Thanks for registering! <br />
          Your login credentials have been sent to your email.
        </Alert>
      )} */}
      {/* Self-hosted has no OAuth apps and no IdP, so social and SSO sign-up
          are hidden entirely — only local email/password auth works. */}
      {!isOSS && (
        <Divider>
          <Typography variant="body2" sx={{ color: "text.disabled" }}>
            or
          </Typography>
        </Divider>
      )}
      <Stack spacing={1.5}>
        {!isOSS && (
          <>
            {/* A Google Marketplace sign-up joins the purchasing organization
                and has no work-email rule, so the notice would be wrong. */}
            {requireWorkEmail && !onboarding_gcp_token && (
              <Typography
                variant="body2"
                sx={{ color: "text.secondary", textAlign: "center" }}
              >
                {WORK_ACCOUNT_SOCIAL_NOTICE}
              </Typography>
            )}
            <LoadingButton
              size="large"
              variant="outlined"
              color="inherit"
              loading={socialLoading === "google"}
              disabled={!!socialLoading}
              onClick={() => handleServiceProvider("google")}
              startIcon={<Iconify icon="logos:google-icon" width={20} />}
            >
              <Typography
                fontWeight={"fontWeightMedium"}
                sx={{ fontSize: "12px" }}
              >
                Continue with Google
              </Typography>
            </LoadingButton>
            {/*
      <Button
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius:"4px",
          display: "flex",
          height: 44,

          color: "text.primary",
          "& .MuiButton-startIcon": {
            marginRight: 0,
            width: 24,
            paddingLeft: 1,
          },
        }}
        startIcon={<Iconify icon="logos:microsoft-icon" width={20} />}
        // onClick={() => handleServiceProvider("github")}
      >
        <Typography
          sx={{
            fontWeight: 500,
            paddingLeft: "10px",
            fontSize: "12px",
            marginRight: -1.5,
          }}
        >
          Continue with Microsoft
        </Typography>
      </Button> */}
            <LoadingButton
              size="large"
              variant="outlined"
              color="inherit"
              loading={socialLoading === "github"}
              disabled={!!socialLoading}
              onClick={() => handleServiceProvider("github")}
              startIcon={
                <Iconify
                  icon="bi:github"
                  width={24}
                  sx={{ color: "text.primary" }}
                />
              }
            >
              <Typography
                fontWeight={"fontWeightMedium"}
                sx={{ fontSize: "12px", color: "text.primary" }}
              >
                Continue with Github
              </Typography>
            </LoadingButton>
            {!onboarding_gcp_token && (
              <Button
                size="large"
                variant="outlined"
                color="inherit"
                disabled={!!socialLoading}
                onClick={handleSsoLogin}
                startIcon={
                  <SvgColor
                    sx={{ marginLeft: 2 }}
                    src="/assets/icons/ic_sso_saml.svg"
                  />
                }
              >
                <Typography
                  fontWeight={"fontWeightMedium"}
                  sx={{ fontSize: "12px", marginRight: -1.5 }}
                >
                  Continue with SSO/SAML
                </Typography>
              </Button>
            )}
          </>
        )}

        {/* The sign-in link leaves a Google Marketplace onboarding token
            behind, so leaving this page for it is never silent. */}
        {onboarding_gcp_token && (
          <Typography
            variant="s1"
            sx={{ color: "text.secondary", textAlign: "center" }}
          >
            {MARKETPLACE_SIGN_IN_NOTICE}
          </Typography>
        )}
        <Typography
          fontSize={"12px"}
          fontWeight={"fontWeightMedium"}
          color="text.secondary"
          sx={{ textAlign: "center" }}
        >
          Have an account?
          <Link
            variant="subtitle2"
            component={RouterLink}
            to={paths.auth.jwt.login + signInSearch(search)}
            sx={{ color: "primary.main" }}
          >
            {" "}
            Sign In
          </Link>
        </Typography>
      </Stack>
    </Stack>
  );

  return (
    // Session replay masks text and input values inside this root.
    <Box
      className={AUTH_REPLAY_MASK_CLASS}
      sx={{ display: "flex", width: "100%", height: "100vh" }}
    >
      <Box
        sx={{
          width: "50%",
          height: "100%",
          display: "flex",
          justifyContent: "center",

          bgcolor: "background.paper",
          overflowY: "auto",
        }}
      >
        <Box
          sx={{
            maxWidth: "640px",
            width: "100%",
            px: 10,
            paddingY: "100px",
            height: "fit-content",
          }}
        >
          <FormProvider methods={methods} onSubmit={onSubmit}>
            {registerSuccess ? (
              <PasswordSentView
                email={email}
                isSubmitting={loading}
                errorMsg={errorMsg}
                password={password}
                setRegisterSuccess={setRegisterSuccess}
              />
            ) : (
              <Stack spacing={4}>
                {renderHead}
                {renderForm}
              </Stack>
            )}
          </FormProvider>
        </Box>
      </Box>

      <Box
        sx={{
          width: "50%",
          height: "100%",
          backgroundColor: "background.neutral",
        }}
      >
        <RightSectionAuth />
      </Box>
    </Box>
  );
}
