import React from "react";
import { Helmet } from "react-helmet-async";

import UnlockAccountView from "src/sections/auth/jwt/unlock-account-view";

// ----------------------------------------------------------------------

export default function UnlockAccountPage() {
  return (
    <>
      <Helmet>
        <title>Unlock Sign-in</title>
      </Helmet>

      <UnlockAccountView />
    </>
  );
}
