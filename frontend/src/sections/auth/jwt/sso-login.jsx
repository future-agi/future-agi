import React, { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import * as z from "zod";
import { useNavigate } from "react-router-dom";

import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";

import { paths } from "src/routes/paths";

import axios, { endpoints } from "src/utils/axios";
import { markAuthMethodPending } from "src/auth/last-auth-method";
import { useMutation } from "@tanstack/react-query";
import { useSnackbar } from "src/components/snackbar";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  BackLink,
  Button,
  Head,
  Ic,
  LinkBtn,
  RHFField,
  Tile,
} from "src/sections/auth/signal/parts";
import { getSsoRedirectUrl } from "./sso-redirect";

// ----------------------------------------------------------------------

const SSOSchema = z.object({
  email: z.string().email("Enter valid email address"),
});

export default function SSOLogin() {
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const defaultValues = { email: "" };

  // Off to the identity provider: the card waits while the browser leaves.
  const [redirecting, setRedirecting] = useState(false);
  // Back from the identity provider: a page restored from the browser's
  // back-forward cache keeps its state, so show the form again.
  useEffect(() => {
    const onShow = (e) => {
      if (e.persisted) setRedirecting(false);
    };
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);

  const { handleSubmit, control, setError } = useForm({
    resolver: zodResolver(SSOSchema),
    defaultValues,
  });

  const { mutate: initiateSSO, isPending: isLoading } = useMutation({
    mutationFn: async (data) => {
      const response = await axios.get(endpoints.auth.ssoLogin(data.email), {
        withCredentials: true,
      });
      return response.data;
    },
    onSuccess: (data) => {
      const redirectUrl = getSsoRedirectUrl(data);
      if (redirectUrl) {
        // This page can be opened directly, without the log in page's button
        // that marks the sign-in as started.
        markAuthMethodPending("sso");
        setRedirecting(true);
        window.location.assign(redirectUrl);
        return;
      }
      if (data.new_org) {
        navigate(paths.auth.jwt.setup_org);
      } else {
        enqueueSnackbar(data.message || "SSO login initiation failed", {
          variant: "error",
        });
      }
      trackEvent(Events.ssoLoginClicked, {
        [PropertyName.mode]: "email",
      });
    },
    // The reason SSO couldn't start shows under the email field.
    meta: { errorHandled: true },
    onError: (error) => {
      const reason =
        (typeof error?.result === "string" && error.result) ||
        error?.result?.error ||
        error?.error ||
        error?.message ||
        error?.detail ||
        "SSO login initiation failed";
      setError("email", { type: "server", message: reason });
    },
  });

  const onSubmit = handleSubmit((data) => {
    initiateSSO(data);
  });

  return (
    <AuthSignalLayout mode="login" stepKey="sso">
      <form
        onSubmit={onSubmit}
        className="sg-body"
        style={{ animation: "none" }}
      >
        <BackLink to={paths.auth.jwt.login}>Back to log in</BackLink>
        <Tile>{Ic.sso(20)}</Tile>
        <Head
          title="Log in with SSO"
          sub="Enter your domain-registered business email. We’ll send you to your company’s identity provider."
        />
        <RHFField
          control={control}
          name="email"
          label="Work email"
          placeholder="you@company.com"
          autoComplete="email"
          autoFocus
        />
        <Button
          type="submit"
          busy={isLoading || redirecting}
          busyLabel={redirecting ? "Redirecting" : "Checking your domain"}
        >
          Continue with SSO
        </Button>
        <p className="sg-foot">
          Don&apos;t have an account?{" "}
          <LinkBtn to={paths.auth.jwt.register}>Sign up</LinkBtn>
        </p>
      </form>
    </AuthSignalLayout>
  );
}
