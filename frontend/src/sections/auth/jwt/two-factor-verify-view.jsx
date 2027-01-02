import React, { useState, useEffect, useMemo } from "react";
import { isDeadTwoFactorSession } from "src/auth/two-factor-errors";
import { passkeyCredentialBody } from "src/auth/passkey-requests";
import { useLocation, useNavigate } from "react-router-dom";

import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";

import { useAuthContext } from "src/auth/hooks";
import { setSession } from "src/auth/context/jwt/utils";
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
import { resolvePostLoginTarget } from "src/utils/postLoginTarget";

import axiosInstance, { endpoints } from "src/utils/axios";
import {
  clearTwoFactorChallenge,
  readTwoFactorChallenge,
  storeTwoFactorChallenge,
} from "src/utils/twoFactorChallenge";
import { useSnackbar } from "src/components/snackbar";

import { startAuthentication } from "@simplewebauthn/browser";

import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  BackLink,
  Button,
  CodeBoxes,
  Field,
  Head,
  Ic,
  LinkBtn,
  Tile,
} from "src/sections/auth/signal/parts";

// ----------------------------------------------------------------------

export default function TwoFactorVerifyView() {
  const { login } = useAuthContext();
  const { isOSS } = useDeploymentMode();
  const defaultPostLoginPath = usePostLoginPath();
  const router = useRouter();
  const navigate = useNavigate();
  const location = useLocation();
  const { enqueueSnackbar } = useSnackbar();

  // Retrieve challenge data from navigation state or sessionStorage
  const getInitialChallengeData = () => {
    if (location.state?.challengeToken) {
      // Fresh navigation from login — persist to sessionStorage
      const data = {
        challengeToken: location.state.challengeToken,
        methods: location.state.methods,
      };
      storeTwoFactorChallenge(data);
      return data;
    }
    // Page refresh or SSO arrival — read the stored challenge
    return readTwoFactorChallenge();
  };

  const [challengeData] = useState(getInitialChallengeData);

  const { challengeToken, methods: availableMethods } = challengeData;

  // Default mode is DERIVED from availableMethods (not stored via useState
  // initializer), so the view stays correct even when HMR preserves the
  // component or when availableMethods changes after mount. A user's
  // explicit pick (via the cross-links) overrides the derived default.
  //
  // Priority: passkey → totp → recovery. Passkey-first — a passkey tap
  // is faster than typing a 6-digit code and is phishing-resistant.
  const [userPickedMode, setUserPickedMode] = useState(null);
  const defaultMode = useMemo(() => {
    const enrolled = availableMethods || [];
    if (enrolled.includes("passkey")) return "passkey";
    if (enrolled.includes("totp")) return "totp";
    return "recovery";
  }, [availableMethods]);
  const mode = userPickedMode ?? defaultMode;
  const [code, setCode] = useState("");
  const [errorMsg, setErrorMsg] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);

  // Redirect to login if no challenge token is present
  useEffect(() => {
    if (!challengeToken) {
      navigate(paths.auth.jwt.login);
    }
  }, [challengeToken, navigate]);

  // --------------- Shared helpers ---------------

  const handleExpiredOrInvalidError = (error) => {
    if (isDeadTwoFactorSession(error)) {
      clearTwoFactorChallenge();
      // Shown on the log-in card, above the form.
      sessionStorage.setItem(
        "auth_error",
        "Verification session expired. Please log in again.",
      );
      navigate(paths.auth.jwt.login);
      return true;
    }
    return false;
  };

  const handleLoginSuccess = async (data) => {
    clearTwoFactorChallenge();

    setSession(data.access, null);

    // login() expects a response-shaped object with { status, data }, and
    // records the refresh cookie the API set.
    await login({ status: 200, data });

    const storedReturnTo = resolvePostLoginTarget(readStoredRedirectUrl(), {
      isOSS,
    });
    const signedInUserId = readSessionUserId();
    const postLoginPath =
      storedReturnTo ||
      (signedInUserId &&
        resolveSectionLandingPath({
          isOSS,
          userId: signedInUserId,
          omegaEnabled: isOmegaConsoleEnabled(),
        })) ||
      defaultPostLoginPath;

    localStorage.setItem("initial-render", "done");
    router.push(data?.new_org ? paths.auth.jwt.setup_org : postLoginPath);
    localStorage.removeItem("redirectUrl");
  };

  // --------------- TOTP verification ---------------

  const handleTotpSubmit = async (e) => {
    e.preventDefault();
    setErrorMsg("");
    setIsSubmitting(true);

    try {
      const response = await axiosInstance.post(
        endpoints.twoFactor.verify.totp,
        {
          challenge_token: challengeToken,
          code,
        },
      );

      await handleLoginSuccess(response.data);
    } catch (error) {
      if (!handleExpiredOrInvalidError(error)) {
        setErrorMsg("Invalid code. Please try again.");
        setCode(""); // the boxes keep focus, so the user can type again
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  // --------------- Recovery code verification ---------------

  const handleRecoverySubmit = async (e) => {
    e.preventDefault();
    setErrorMsg("");
    setIsSubmitting(true);

    try {
      const response = await axiosInstance.post(
        endpoints.twoFactor.verify.recovery,
        {
          challenge_token: challengeToken,
          code,
        },
      );

      const data = response.data;

      if (data.recovery_codes_warning) {
        enqueueSnackbar(data.recovery_codes_warning, { variant: "warning" });
      }

      await handleLoginSuccess(data);
    } catch (error) {
      if (!handleExpiredOrInvalidError(error)) {
        setErrorMsg("Invalid recovery code. Please try again.");
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  // --------------- Passkey verification ---------------

  const handlePasskeySubmit = async () => {
    setErrorMsg("");
    setIsSubmitting(true);

    try {
      // Step 1: Get WebAuthn authentication options from the server
      const optionsResponse = await axiosInstance.post(
        endpoints.twoFactor.verify.passkeyOptions,
        {
          challenge_token: challengeToken,
        },
      );

      const options = optionsResponse.data;

      // Step 2: Trigger the browser WebAuthn ceremony
      const assertionResponse = await startAuthentication({
        optionsJSON: options,
      });

      // Step 3: Send the credential back for verification
      const verifyResponse = await axiosInstance.post(
        endpoints.twoFactor.verify.passkey,
        passkeyCredentialBody(assertionResponse, {
          challenge_token: challengeToken,
          session_id: options.session_id,
        }),
      );

      await handleLoginSuccess(verifyResponse.data);
    } catch (error) {
      if (!handleExpiredOrInvalidError(error)) {
        // WebAuthn can throw DOMException if the user cancels
        if (error?.name === "NotAllowedError") {
          setErrorMsg("Passkey verification was cancelled.");
        } else {
          setErrorMsg("Passkey verification failed. Please try again.");
        }
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  // --------------- Mode switching ---------------

  const switchMode = (newMode) => {
    setUserPickedMode(newMode);
    setCode("");
    setErrorMsg("");
  };

  // --------------- Render helpers ---------------

  const backToLogin = (
    <BackLink
      to={paths.auth.jwt.login}
      onClick={clearTwoFactorChallenge}
    >
      Back to log in
    </BackLink>
  );

  const link = (to, label, icon) =>
    availableMethods?.includes(to) ? (
      <LinkBtn key={to} disabled={isSubmitting} onClick={() => switchMode(to)}>
        {icon}
        {label}
      </LinkBtn>
    ) : null;

  // --------------- TOTP mode ---------------

  const renderTotpForm = () => (
    <form
      onSubmit={handleTotpSubmit}
      className="sg-body"
      style={{ animation: "none" }}
    >
      {backToLogin}
      <Tile>{Ic.shield(20)}</Tile>
      <Head
        title="Two-factor authentication"
        sub="Enter the 6-digit code from your authenticator app."
      />
      <div className="sg-field">
        <div className="sg-label">
          <span>Authentication code</span>
        </div>
        <CodeBoxes
          value={code}
          onChange={setCode}
          error={!!errorMsg}
          dim={isSubmitting}
          autoFocus
        />
        {errorMsg && (
          <div className="sg-help err" role="alert">
            {errorMsg}
          </div>
        )}
      </div>
      <Button
        type="submit"
        busy={isSubmitting}
        busyLabel="Verifying"
        disabled={code.length !== 6}
      >
        Verify
      </Button>
      <div className="sg-row">
        {link("recovery", "Use a recovery code")}
        {link("passkey", "Use a passkey instead", Ic.key(16))}
      </div>
    </form>
  );

  // --------------- Recovery mode ---------------

  const renderRecoveryForm = () => (
    <form
      onSubmit={handleRecoverySubmit}
      className="sg-body"
      style={{ animation: "none" }}
    >
      {backToLogin}
      <Tile>{Ic.shield(20)}</Tile>
      <Head
        title="Use a recovery code"
        sub="Enter one of your recovery codes. Each code can only be used once."
      />
      <Field
        name="recovery-code"
        label="Recovery code"
        placeholder="Enter recovery code"
        value={code}
        onChange={(e) => setCode(e.target.value)}
        autoComplete="off"
        autoFocus
        dim={isSubmitting}
        error={errorMsg || undefined}
      />
      <Button
        type="submit"
        busy={isSubmitting}
        busyLabel="Verifying"
        disabled={!code.trim()}
      >
        Verify
      </Button>
      <div className="sg-row">
        {link("totp", "Use authenticator app instead")}
        {link("passkey", "Use a passkey instead", Ic.key(16))}
      </div>
    </form>
  );

  // --------------- Passkey mode ---------------

  const renderPasskeyForm = () => (
    <>
      {backToLogin}
      <Tile>{Ic.key(20)}</Tile>
      <Head
        title="Verify with passkey"
        sub="Use your passkey to complete sign in."
      />
      {errorMsg && (
        <Alert kind={/cancelled/i.test(errorMsg) ? "warn" : "bad"}>
          {errorMsg}
        </Alert>
      )}
      <Button
        busy={isSubmitting}
        busyLabel="Waiting for your passkey"
        onClick={handlePasskeySubmit}
      >
        Verify with passkey
      </Button>
      <div className="sg-row">
        {link("totp", "Use authenticator app instead")}
        {link("recovery", "Use a recovery code")}
      </div>
    </>
  );

  // --------------- Main render ---------------

  const renderContent = () => {
    switch (mode) {
      case "recovery":
        return renderRecoveryForm();
      case "passkey":
        return renderPasskeyForm();
      case "totp":
      default:
        return renderTotpForm();
    }
  };

  if (!challengeToken) {
    return null;
  }

  return (
    <AuthSignalLayout mode="login" stepKey={mode}>
      {renderContent()}
    </AuthSignalLayout>
  );
}
