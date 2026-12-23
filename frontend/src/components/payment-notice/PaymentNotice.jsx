import React, { useState } from "react";
import { Alert, Button } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { Link as RouterLink, useLocation } from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import { ROLES } from "src/utils/rolePermissionMapping";

const DISMISSED_KEY = "payment-notice-dismissed";
const PAYMENT_NOTICES = ["payment-past-due", "payment-unpaid"];

// These pages list every billing notice themselves.
const PAGES_WITH_NOTICES = [
  paths.dashboard.settings.billing,
  paths.dashboard.settings.usageSummary,
];

// A failed payment, on every page and from the first day, for the people who
// can settle it. Without it the first sign is a refused call.
export default function PaymentNotice() {
  const { user } = useAuthContext();
  const { isCloud } = useDeploymentMode();
  const { pathname } = useLocation();
  const [dismissed, setDismissed] = useState(() =>
    sessionStorage.getItem(DISMISSED_KEY),
  );

  const canPay = [ROLES.OWNER, ROLES.ADMIN].includes(user?.organization_role);
  const { data: notice } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) =>
      res.data?.result?.banners?.find((b) => PAYMENT_NOTICES.includes(b.id)) ??
      null,
    enabled: isCloud && canPay,
    staleTime: 5 * 60 * 1000,
    meta: { errorHandled: true },
  });

  if (!isCloud || !canPay || !notice) return null;
  if (notice.dismissible && dismissed === notice.id) return null;
  if (PAGES_WITH_NOTICES.some((page) => pathname.startsWith(page))) return null;

  const dismiss = () => {
    sessionStorage.setItem(DISMISSED_KEY, notice.id);
    setDismissed(notice.id);
  };

  return (
    <Alert
      data-testid="payment-notice"
      severity={notice.type === "error" ? "error" : "warning"}
      sx={{ borderRadius: 0, flexShrink: 0 }}
      action={
        <>
          <Button
            color="inherit"
            size="small"
            component={RouterLink}
            to={paths.dashboard.settings.billing}
            sx={{ whiteSpace: "nowrap" }}
          >
            Open billing
          </Button>
          {notice.dismissible && (
            <Button color="inherit" size="small" onClick={dismiss}>
              Dismiss
            </Button>
          )}
        </>
      }
    >
      {notice.message}
    </Alert>
  );
}
