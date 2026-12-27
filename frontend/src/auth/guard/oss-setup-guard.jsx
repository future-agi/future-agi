import React, { Suspense, useState } from "react";
import PropTypes from "prop-types";
import { Navigate } from "react-router-dom";

import { paths } from "src/routes/paths";
import { SplashScreen } from "src/components/loading-screen";
import { useAuthContext } from "src/auth/hooks";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { isValidationDone } from "src/sections/oss-first-run/ossFlowState";
import lazyWithRetry from "src/utils/lazyWithRetry";

const SignupUnreachable = lazyWithRetry(
  () => import("src/sections/auth/jwt/signup-unreachable"),
);

// ----------------------------------------------------------------------

// Signup is the end of the first-run flow, so anyone arriving before the checks
// gets them first. Signed-in users already have an account and bypass setup.
// Once an account exists on a self-hosted install, setup is over: visitors are
// sent to login, or get the form while the operator keeps sign-up open
// (SIGNUP_MODE=open). Which of these it is, only the server knows: while it
// does not answer, the page says so and asks again when the visitor wants.
export default function OssSetupGuard({ children }) {
  const { authenticated } = useAuthContext();
  const {
    isOSS,
    accountExists,
    publicSignupOpen,
    isLoading,
    isSuccess,
    refetch,
  } = useDeploymentMode();
  const [retrying, setRetrying] = useState(false);

  const retry = async () => {
    setRetrying(true);
    await refetch();
    setRetrying(false);
  };

  if (authenticated) return children;
  if (isLoading && !retrying) return <SplashScreen />;
  if (!isSuccess) {
    return (
      <Suspense fallback={<SplashScreen />}>
        <SignupUnreachable busy={retrying} onRetry={retry} />
      </Suspense>
    );
  }

  if (isOSS && accountExists) {
    if (publicSignupOpen) return children;
    return <Navigate to={paths.auth.jwt.login} replace />;
  }

  if (isOSS && !isValidationDone()) {
    return <Navigate to={paths.ossSetup} replace />;
  }

  return children;
}

OssSetupGuard.propTypes = {
  children: PropTypes.node,
};
