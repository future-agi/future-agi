import React from "react";
import { Helmet } from "react-helmet-async";
import { Link as RouterLink } from "react-router-dom";
import { Box, Link } from "@mui/material";
import Iconify from "src/components/iconify";
import { useAuthContext } from "src/auth/hooks";
import { GATEWAY_KEYS_AUDIT_HISTORY_PATH } from "src/api/accounts/organizationAuditLogs";
import KeyManagementSection from "src/sections/gateway/keys/KeyManagementSection";

const GatewayKeys = () => {
  const { user } = useAuthContext();
  const isOrgAdmin =
    user?.organization_role === "Owner" || user?.organization_role === "Admin";

  return (
    <>
      <Helmet>
        <title>Gateway API keys | Future AGI</title>
      </Helmet>
      {isOrgAdmin && (
        <Box
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            px: { xs: 2, sm: 3 },
            pt: 1.5,
          }}
        >
          <Link
            component={RouterLink}
            to={GATEWAY_KEYS_AUDIT_HISTORY_PATH}
            underline="hover"
            variant="body2"
            data-testid="gateway-keys-audit-history-link"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.75,
              fontWeight: 500,
            }}
          >
            <Iconify icon="solar:history-linear" width={16} />
            View key audit history
          </Link>
        </Box>
      )}
      <KeyManagementSection />
    </>
  );
};

export default GatewayKeys;
