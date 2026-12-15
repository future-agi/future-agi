import React, { useState } from "react";
import { useMutation } from "@tanstack/react-query";

import Alert from "@mui/material/Alert";
import Card from "@mui/material/Card";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";

import { useAuthContext } from "src/auth/hooks";
import { useSnackbar } from "src/components/snackbar";
import axios, { endpoints } from "src/utils/axios";

// ----------------------------------------------------------------------

export default function AccountChangePassword() {
  const { user } = useAuthContext();
  const { enqueueSnackbar } = useSnackbar();
  const [sent, setSent] = useState(false);

  const userEmail = user?.email || "";
  const isSsoUser = Boolean(user?.signs_in_with_sso);

  const {
    mutate: sendResetLink,
    isPending,
    isError,
  } = useMutation({
    mutationFn: async () =>
      axios.post(endpoints.auth.passwordResetInitiate, {
        email: userEmail,
      }),
    meta: { errorHandled: true },
    onSuccess: () => {
      setSent(true);
      enqueueSnackbar(
        "A link to change your password has been sent to your email",
        { variant: "success" },
      );
    },
    onError: () => {
      enqueueSnackbar("Failed to send password reset link. Please try again.", {
        variant: "error",
      });
    },
  });

  return (
    <Stack component={Card} spacing={2.5} sx={{ p: 3 }}>
      <Stack spacing={0.5}>
        <Typography variant="m3" fontWeight={600}>
          Change Password
        </Typography>
        <Typography variant="s2" color="text.secondary">
          {isSsoUser
            ? "Your account signs in with single sign-on. Manage your password through your identity provider."
            : userEmail
              ? `Password changes are completed via a reset link sent to ${userEmail}.`
              : "Password changes are completed via a reset link sent to your account email."}
        </Typography>
      </Stack>

      {sent && (
        <Alert severity="success">
          A link to change your password has been sent to {userEmail}.
        </Alert>
      )}

      {isError && !sent && (
        <Alert severity="error">
          Failed to send password reset link. Please try again.
        </Alert>
      )}

      <LoadingButton
        variant="contained"
        loading={isPending}
        disabled={isSsoUser || !userEmail}
        onClick={() => {
          setSent(false);
          sendResetLink();
        }}
        sx={{ alignSelf: "flex-start" }}
      >
        Send Password Reset Link
      </LoadingButton>
    </Stack>
  );
}
