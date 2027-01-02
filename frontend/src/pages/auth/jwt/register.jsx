import React from "react";
import { Helmet } from "react-helmet-async";

import JwtRegisterView from "src/sections/auth/jwt/jwt-register-view";

// ----------------------------------------------------------------------

export default function RegisterPage() {
  return (
    <>
      <Helmet>
        <title>Register</title>
      </Helmet>

      <JwtRegisterView />
    </>
  );
}
