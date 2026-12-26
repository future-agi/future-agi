import React from "react";
import { Alert, Link } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

/** The day of the removal and the 13 days after it. The server counts in UTC too. */
const DAYS_AFTER_TODAY = 13;

const lastDay = () =>
  new Date(Date.now() + DAYS_AFTER_TODAY * 86_400_000).toLocaleDateString(
    "en-US",
    { year: "numeric", month: "long", day: "numeric", timeZone: "UTC" },
  );

/**
 * Single sign-on goes on for some days after the Security Pack, and then ends for
 * everybody in the organization. While it is on, "Forgot password" sends nothing, and
 * no page switches it off. So whoever removes the pack reads this first; the removal
 * is not refused.
 */
export default function SingleSignOnNotice() {
  const { data, isPending } = useQuery({
    queryKey: ["single-sign-on-providers"],
    queryFn: () => axios.get(endpoints.auth.ssoProviders),
    retry: false,
    meta: { errorHandled: true },
  });
  const providers = data?.data?.result?.results;
  if (isPending || (providers && !providers.some((one) => one.is_enabled)))
    return null;

  return (
    <Alert severity="warning" data-testid="single-sign-on-ends" sx={{ my: 2 }}>
      {providers
        ? "Single sign-on is on for your organization. It alone goes on"
        : "If your organization uses single sign-on, it alone goes on"}
      {` until ${lastDay()}. `}
      After that day nobody can sign in with it any more, and &quot;Forgot
      password&quot; does not work while it is on. Before then, write to{" "}
      <Link href="mailto:support@futureagi.com">support@futureagi.com</Link> to
      have it switched off. Then everybody can set a password.
    </Alert>
  );
}
