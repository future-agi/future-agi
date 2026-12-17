import React from "react";
import { Helmet } from "react-helmet-async";

import JwtLoginView from "src/sections/auth/jwt/jwt-login-view";

// ----------------------------------------------------------------------

export default function LoginPage() {
  return (
    <>
      <Helmet>
        <title>Login</title>
      </Helmet>

      <JwtLoginView />
    </>
  );
}
