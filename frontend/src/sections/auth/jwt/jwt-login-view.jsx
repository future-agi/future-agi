import React, { useCallback, useEffect } from "react";
import * as Yup from "yup";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import Link from "@mui/material/Link";
import Alert from "@mui/material/Alert";
import Stack from "@mui/material/Stack";
import IconButton from "@mui/material/IconButton";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import InputAdornment from "@mui/material/InputAdornment";
import Divider from "@mui/material/Divider";

import { paths } from "src/routes/paths";
import { RouterLink } from "src/routes/components";
import { useRouter } from "src/routes/hooks";

import { useBoolean } from "src/hooks/use-boolean";
import { useAuthContext } from "src/auth/hooks";
import { setSession, setRefreshToken } from "src/auth/context/jwt/utils";

import Iconify from "src/components/iconify";
import FormProvider, { RHFTextField } from "src/components/hook-form";
import { useSearchParams, useNavigate, useLocation } from "react-router-dom";
import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";
import { Box, Button, CircularProgress } from "@mui/material";
import axiosInstance, { endpoints } from "src/utils/axios";
import { LOGIN_ERROR_CODES } from "src/utils/constants";
import { useSnackbar } from "src/components/snackbar";
import { useMutation } from "@tanstack/react-query";
import { useParams } from "src/routes/hooks";
import { getRecaptchaToken } from "src/utils/recaptchaService";
import logger from "src/utils/logger";
import { FormCheckboxField } from "src/components/FormCheckboxField";
import SvgColor from "src/components/svg-color";
import RegionSelect from "src/components/RegionSelect";
import {
  browserSupportsWebAuthn,
  startAuthentication,
} from "@simplewebauthn/browser";
import RightSectionAuth from "./RightSectionAuth";
import { consumePasswordSuccessNotice } from "./password-success-notice";
import { redirectHostForLog } from "./sso-redirect";
import { isValidUtm } from "src/utils/utmUtils";
import { safeInAppPath } from "src/utils/safeInAppPath";
import {
  useDeploymentMode,
  usePostLoginPath,
} from "src/hooks/useDeploymentMode";
import {
  CONTACT_US_URL,
  MARKETPLACE_LINK_NOTICE,
  OAUTH_DENIAL,
  RETRYABLE_DENIALS,
  decodeReason,
  getOAuthDenial,
  lastSocialProvider,
  marketplaceSignInLink,
  marketplaceSignupStarted,
  rememberSocialProvider,
} from "./social-signup";
import RecaptchaAlert from "./recaptcha-alert";

// ----------------------------------------------------------------------

export default function JwtLoginView() {
  const { login } = useAuthContext();
  const postLoginPath = usePostLoginPath();
  const router = useRouter();
  const [errorMsg, setErrorMsg] = useState("");
  const [searchParams] = useSearchParams();
  const returnTo = safeInAppPath(searchParams.get("returnTo"));
  // Persist returnTo on a login action so it survives flows that drop the
  // URL param (OAuth round-trip, login → setup-org).
  const persistReturnTo = () => {
    if (returnTo) {
      localStorage.setItem("redirectUrl", returnTo);
    }
  };
  const password = useBoolean();
  const navigate = useNavigate();
  const { search } = useLocation();
  const { enqueueSnackbar } = useSnackbar();
  const { uuid, token } = useParams();

  const navigateAfterSignIn = (target) => {
    // Leave the invitation document and its page-lifetime replay block behind.
    if (token) window.location.replace(target);
    else router.push(target);
  };
  const returnAfterSignIn = () => {
    if (returnTo) localStorage.setItem("initial-render", "done");
    localStorage.removeItem("redirectUrl");
    navigateAfterSignIn(returnTo || postLoginPath);
  };

  // Only apply OSS treatment on a confirmed "oss" response; a failed
  // deployment-info read falls back to the full login (social/SSO shown).
  const { isOSS, isSuccess: modeConfirmed } = useDeploymentMode();
  const showSocial = !(modeConfirmed && isOSS);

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
    onSuccess: (response) => {
      // Replace the accept step, so Back never returns to a used link.
      navigate(`/auth/jwt/invitation/set-password/${uuid}/${token}`, {
        replace: true,
        state: {
          email: response.data?.email,
          orgName: response.data?.org_name,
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
      enqueueSnackbar(
        error?.error ||
          error?.message ||
          error?.detail ||
          "Failed to accept invitation",
        { variant: "error" },
      );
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
      consumePasswordSuccessNotice(enqueueSnackbar);
    }
  }, []);

  const LoginSchema = Yup.object().shape({
    email: Yup.string()
      .transform((value) => (typeof value === "string" ? value.trim() : value))
      .required("Email is required")
      .email("Email must be a valid email address"),
    password: Yup.string().required("Password is required"),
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
    setRecaptchaFailed(false);
    // isSubmitting keeps Continue spinning while the token is fetched; the
    // service bounds that wait, and never returns an empty token when a site
    // key is configured.
    let token;
    try {
      token = await getRecaptchaToken("login");
    } catch (err) {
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
        // User was removed from their org — redirect to org-removed page
        if (response.data.requires_org_setup) {
          setSession(response.data.access, null);
          if (response.data.refresh) setRefreshToken(response.data.refresh);
          navigateAfterSignIn(paths.auth.jwt.org_removed);
          return;
        }
        // User has 2FA enabled — redirect to 2FA verification
        if (response.data.requires_two_factor) {
          navigate(paths.auth.jwt.twoFactor, {
            state: {
              challengeToken: response.data.challenge_token,
              methods: response.data.methods,
              email: data.email,
            },
          });
          return;
        }
        await login(response);
        sessionStorage.removeItem("2fa_challenge");
        if (response.data.new_org) {
          localStorage.setItem("signupProvider", "email");
          navigateAfterSignIn(paths.auth.jwt.setup_org);
        } else {
          returnAfterSignIn();
        }
      }
    } catch (error) {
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
            setErrorMsg("Enter a valid Email and password combination");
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
          setErrorMsg(
            "No account found with this email. Please sign up to create one",
          );
        } else if (error?.result?.error === "Account deactivated") {
          setErrorMsg(
            error?.result?.message ||
              "Your account has been deactivated. Please contact your organization admin.",
          );
        } else if (error?.result?.error === "Invalid credentials") {
          setErrorMsg("Enter a valid Email and password combination");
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
    try {
      persistReturnTo();
      setPasskeyLoading(true);
      // Get authentication options from server
      const optionsRes = await axiosInstance.post(
        endpoints.passkey.authenticateOptions,
      );
      const options = optionsRes.data;

      // Trigger browser WebAuthn ceremony
      const assertionResponse = await startAuthentication({
        optionsJSON: options,
      });

      // Verify with server
      const verifyRes = await axiosInstance.post(
        endpoints.passkey.authenticateVerify,
        {
          credential: JSON.stringify(assertionResponse),
          session_id: options.session_id,
        },
      );

      if (verifyRes.status === 200) {
        await login(verifyRes);
        returnAfterSignIn();
      }
    } catch (error) {
      if (error?.name === "NotAllowedError") {
        enqueueSnackbar("Passkey sign-in was cancelled.", {
          variant: "info",
        });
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
      setPasskeyLoading(false);
    }
  };

  const handleSsoLogin = () => {
    persistReturnTo();
    // Navigate to SSO login page
    navigate(paths.auth.jwt.sso);
  };

  const handleServiceProvider = async (provider) => {
    if (socialLoading) return;
    setSocialLoading(provider);
    persistReturnTo();
    trackEvent(Events.ssoLoginClicked, {
      [PropertyName.mode]: provider,
    });
    try {
      // withCredentials keeps the cookie that ties the provider's callback to
      // this browser.
      const response = await axiosInstance.get(
        endpoints.auth.service(provider),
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

  // Provider of the refused attempt, when a retry can repeat it. The register
  // page leaves none for a Marketplace sign-up, whose token a retry cannot
  // send; the banner then offers no retry.
  const retryProvider = lastSocialProvider();

  const handleRetrySocial = () => {
    setDenial(null);
    setErrorMsg("");
    handleServiceProvider(retryProvider);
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

  const renderHead = (
    <Stack sx={{ mb: 4 }}>
      <Typography
        fontWeight={"fontWeightSemiBold"}
        sx={{
          fontSize: "24px",
          color: "text.primary",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        Welcome to FutureAGI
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
        Your AI Agent Engineering and Optimization Platform
      </Typography>
    </Stack>
  );

  const renderForm = (
    <Stack spacing={2} sx={{ maxWidth: "440px" }}>
      <RegionSelect />
      <RHFTextField
        name="email"
        label="Email address"
        placeholder="Enter email ID"
        autoComplete="email"
        sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
        size="medium"
      />

      <RHFTextField
        name="password"
        label="Password"
        placeholder="Enter password"
        type={password.value ? "text" : "password"}
        autoComplete="current-password"
        sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
        InputProps={{
          endAdornment: (
            <InputAdornment position="end">
              <IconButton onClick={password.onToggle} edge="end">
                <Iconify
                  icon={
                    password.value ? "solar:eye-bold" : "solar:eye-closed-bold"
                  }
                />
              </IconButton>
            </InputAdornment>
          ),
        }}
        size="medium"
      />
      {!!errorMsg && (
        <Alert
          icon={
            <Iconify
              icon="solar:danger-triangle-linear"
              color="status.danger.fg"
            />
          }
          severity="error"
          action={
            RETRYABLE_DENIALS.has(nextStep) && retryProvider ? (
              <Button
                color="inherit"
                size="small"
                disabled={!!socialLoading}
                onClick={handleRetrySocial}
              >
                Try again
              </Button>
            ) : undefined
          }
        >
          {/* Own element, so the refusal text stays a whole match apart from
              the next-step line below it. */}
          <Box>{errorMsg}</Box>
          {marketplaceRefusal && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              {MARKETPLACE_LINK_NOTICE}
            </Typography>
          )}
          {nextStep === OAUTH_DENIAL.callbackFailed && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              Try again, or sign in with your email and password.
            </Typography>
          )}
          {nextStep === OAUTH_DENIAL.emailUnverified && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              Verify the address with your provider and try again, or{" "}
              <Link
                component={RouterLink}
                to={paths.auth.jwt.register}
                color="inherit"
                underline="always"
              >
                sign up with your email address
              </Link>
              .
            </Typography>
          )}
          {nextStep === OAUTH_DENIAL.workEmailRequired && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              <Link
                component={RouterLink}
                to={paths.auth.jwt.register}
                color="inherit"
                underline="always"
              >
                Sign up with your work email
              </Link>{" "}
              or{" "}
              <Link
                href={CONTACT_US_URL}
                target="_blank"
                rel="noopener noreferrer"
                color="inherit"
                underline="always"
              >
                contact us
              </Link>
              .
            </Typography>
          )}
          {nextStep === OAUTH_DENIAL.accountInactive && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              If you are the administrator,{" "}
              <Link
                href={CONTACT_US_URL}
                target="_blank"
                rel="noopener noreferrer"
                color="inherit"
                underline="always"
              >
                contact us
              </Link>
              .
            </Typography>
          )}
          {nextStep === OAUTH_DENIAL.accountExists && (
            <Typography variant="body2" sx={{ mt: 0.5 }}>
              Sign in to that account with its email and password, or{" "}
              <Link
                href={paths.auth.jwt["forget-password"]}
                color="inherit"
                underline="always"
              >
                reset the password
              </Link>
              .
            </Typography>
          )}
        </Alert>
      )}
      {/* With no banner to hold it, the Marketplace next step shows on its
          own. */}
      {marketplaceRefusal && !errorMsg && (
        <Alert
          icon={
            <Iconify icon="solar:info-circle-linear" color="status.info.fg" />
          }
          severity="info"
        >
          {MARKETPLACE_LINK_NOTICE}
        </Alert>
      )}
      {recaptchaFailed && (
        <RecaptchaAlert onRetry={onSubmit} disabled={isSubmitting} />
      )}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ marginTop: -1 }}
      >
        <FormCheckboxField
          control={methods.control}
          label={"Remember me"}
          fieldName={"rememberMe"}
          helperText={undefined}
          defaultValue={true}
          labelProps={{
            gap: 1,
          }}
          checkboxSx={{
            padding: 0,
            "&.Mui-checked": {
              color: "primary.light",
            },
          }}
          labelPlacement="end"
          size={"medium"}
        />
        {/* <Stack direction="row" alignItems="center" spacing={1}>
          <Checkbox defaultChecked size="small" sx={{ mr: "-11px" }} />
          <Typography variant="body2">Remember me</Typography>
        </Stack> */}

        <Link
          variant="body2"
          color="primary"
          underline="always"
          href={paths.auth.jwt["forget-password"]}
          onClick={() => {
            trackEvent(Events.forgotPasswordClicked, {
              [PropertyName.click]: true,
            });
          }}
        >
          Forgot Password
        </Link>
      </Stack>

      <LoadingButton
        size="large"
        fullWidth
        color="primary"
        type="submit"
        variant="contained"
        loading={isSubmitting}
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
      {showSocial && (
        <Divider>
          <Typography variant="body2" sx={{ color: "text.disabled" }}>
            or
          </Typography>
        </Divider>
      )}
      <Stack spacing={1.5}>
        {showSocial && browserSupportsWebAuthn() && (
          <LoadingButton
            size="large"
            variant="outlined"
            color="inherit"
            loading={passkeyLoading}
            onClick={handlePasskeyLogin}
            startIcon={<Iconify icon="solar:key-bold" width={20} />}
          >
            <Typography
              fontWeight={"fontWeightMedium"}
              sx={{ fontSize: "12px" }}
            >
              Sign in with Passkey
            </Typography>
          </LoadingButton>
        )}
        {showSocial && (
          <>
            {showSocialSignIn && (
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
            )}

            {/* <Button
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
            {showSocialSignIn && (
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
            )}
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
          </>
        )}

        {/* ✅ Added Create Account Link */}
        {!marketplaceRefusal && (
          <Typography
            fontSize={"12px"}
            fontWeight={"fontWeightMedium"}
            color="text.secondary"
            sx={{ textAlign: "center" }}
          >
            Don’t have an account?
            <Link
              variant="subtitle2"
              component={RouterLink}
              to={paths.auth.jwt.register + search}
              sx={{ color: "primary.main" }}
            >
              {" "}
              Sign up
            </Link>
          </Typography>
        )}
      </Stack>
    </Stack>
  );

  // Show loading screen while accepting an invitation (token present but not yet failed)
  if (token && !inviteFailed) {
    return (
      <Box sx={{ width: "100%", height: "100vh", display: "flex" }}>
        <Box
          sx={{
            width: "50%",
            height: "100vh",
            display: "flex",
            justifyContent: "center",
            alignItems: "center",
            bgcolor: "background.paper",
            overflowY: "auto",
          }}
        >
          <Stack spacing={2} alignItems="center">
            <CircularProgress size={32} />
            <Typography
              fontWeight="fontWeightMedium"
              sx={{ fontSize: "16px", color: "text.secondary" }}
            >
              Accepting your invitation...
            </Typography>
          </Stack>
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

  return (
    <Box sx={{ width: "100%", height: "100vh", display: "flex" }}>
      {/* Left Side - Form */}
      <Box
        sx={{
          width: "50%",
          height: "100vh",
          display: "flex",
          justifyContent: "center",

          bgcolor: "background.paper",
          overflowY: "auto",
        }}
      >
        <Box
          sx={{
            maxWidth: "640px",
            paddingY: "100px",
            width: "100%",
            px: 10,
            height: "fit-content",
          }}
        >
          <FormProvider methods={methods} onSubmit={onSubmit}>
            {renderHead}
            {renderForm}
          </FormProvider>
        </Box>
      </Box>

      {/* Right Side - Image with Text Overlay */}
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
