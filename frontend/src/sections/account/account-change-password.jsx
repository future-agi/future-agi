import React, { useState } from "react";
import PropTypes from "prop-types";
import * as Yup from "yup";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";
import { useMutation } from "@tanstack/react-query";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Card from "@mui/material/Card";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import IconButton from "@mui/material/IconButton";
import LoadingButton from "@mui/lab/LoadingButton";
import InputAdornment from "@mui/material/InputAdornment";

import { useBoolean } from "src/hooks/use-boolean";
import { useAuthContext } from "src/auth/hooks";
import { setRefreshToken, setSession } from "src/auth/context/jwt/utils";

import Iconify from "src/components/iconify";
import { useSnackbar } from "src/components/snackbar";
import FormProvider, { RHFTextField } from "src/components/hook-form";
import axios, { endpoints } from "src/utils/axios";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import logger from "src/utils/logger";

// ----------------------------------------------------------------------

export default function AccountChangePassword({
  onSuccess,
  embedded = false,
} = {}) {
  const { user } = useAuthContext();
  const { enqueueSnackbar } = useSnackbar();
  const [sent, setSent] = useState(false);

  const userEmail = user?.email || "";
  const isSsoUser = Boolean(user?.signs_in_with_sso);

  const password = useBoolean();
  const confirmNewPasswordVisibility = useBoolean();

  const ChangePassWordSchema = Yup.object().shape({
    oldPassword: Yup.string().required("Current password is required"),
    newPassword: Yup.string()
      .required("New password is required")
      .min(8, "Password must be at least 8 characters")
      .max(128, "Password must not exceed 128 characters")
      .matches(/[a-zA-Z]/, "Password must contain at least one letter")
      .matches(
        /[\d\p{P}\p{S}]/u,
        "Password must contain at least one number or special character",
      )
      .test(
        "no-match",
        "New password must be different than current password",
        (value, { parent }) => value !== parent.oldPassword,
      ),
    confirmNewPassword: Yup.string()
      .required("Confirm new password is required")
      .oneOf([Yup.ref("newPassword")], "Passwords must match"),
  });

  const defaultValues = {
    oldPassword: "",
    newPassword: "",
    confirmNewPassword: "",
  };

  const methods = useForm({
    resolver: yupResolver(ChangePassWordSchema),
    defaultValues,
  });

  const {
    reset,
    handleSubmit,
    formState: { isSubmitting },
  } = methods;

  const onSubmit = handleSubmit(async (data) => {
    try {
      const response = await axios.post(endpoints.auth.changePassword, {
        current_password: data.oldPassword,
        new_password: data.newPassword,
        repeat_password: data.confirmNewPassword,
      });
      const result = response?.data?.result || {};
      if (result.access) {
        setSession(result.access);
      }
      if (result.refresh) {
        setRefreshToken(result.refresh);
      }
      reset();
      enqueueSnackbar(result.message || "Password changed successfully.", {
        variant: "success",
      });
      if (onSuccess) {
        onSuccess();
      }
    } catch (error) {
      logger.error("Failed to change password", error);
      const message = getRequestErrorMessage(
        error,
        "Failed to change password. Please check your current password and try again.",
      );
      enqueueSnackbar(message, { variant: "error" });
    }
  });

  // A user who does not know the current password gets a reset link instead.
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

  const containerProps = embedded
    ? { component: Box, spacing: 2.5, sx: { pt: 1 } }
    : { component: Card, spacing: 3, sx: { p: 3 } };

  const resetLinkSection = (
    <Stack spacing={1.5}>
      <Typography variant="s2" color="text.secondary">
        {isSsoUser
          ? "Your account signs in with single sign-on. Manage your password through your identity provider."
          : userEmail
            ? `Forgot your current password? Get a reset link sent to ${userEmail}.`
            : "Forgot your current password? Get a reset link sent to your account email."}
      </Typography>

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
        variant="outlined"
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

  // SSO accounts have no password here: show only the identity-provider note.
  if (isSsoUser) {
    return <Stack {...containerProps}>{resetLinkSection}</Stack>;
  }

  return (
    <FormProvider methods={methods} onSubmit={onSubmit}>
      <Stack {...containerProps}>
        <RHFTextField
          name="oldPassword"
          type={password.value ? "text" : "password"}
          label="Current Password"
          placeholder="Enter current password"
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  onClick={password.onToggle}
                  edge="end"
                  aria-label="Toggle password visibility"
                >
                  <Iconify
                    icon={
                      password.value
                        ? "solar:eye-bold"
                        : "solar:eye-closed-bold"
                    }
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
        />

        <RHFTextField
          name="newPassword"
          label="New Password"
          placeholder="New password"
          type={password.value ? "text" : "password"}
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  onClick={password.onToggle}
                  edge="end"
                  aria-label="Toggle new password visibility"
                >
                  <Iconify
                    icon={
                      password.value
                        ? "solar:eye-bold"
                        : "solar:eye-closed-bold"
                    }
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
          helperText={
            <Stack component="span" direction="row" alignItems="center">
              <Iconify
                icon="solar:info-circle-linear"
                width={16}
                sx={{ mr: 0.5 }}
              />{" "}
              At least 8 characters with a letter and a number or symbol
            </Stack>
          }
        />

        <RHFTextField
          name="confirmNewPassword"
          type={confirmNewPasswordVisibility.value ? "text" : "password"}
          label="Confirm New Password"
          placeholder="Confirm new password"
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  onClick={confirmNewPasswordVisibility.onToggle}
                  edge="end"
                  aria-label="Toggle confirm password visibility"
                >
                  <Iconify
                    icon={
                      confirmNewPasswordVisibility.value
                        ? "solar:eye-bold"
                        : "solar:eye-closed-bold"
                    }
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
        />

        <LoadingButton
          type="submit"
          variant="contained"
          loading={isSubmitting}
          sx={{ ml: "auto" }}
        >
          Change Password
        </LoadingButton>

        {resetLinkSection}
      </Stack>
    </FormProvider>
  );
}

AccountChangePassword.propTypes = {
  onSuccess: PropTypes.func,
  embedded: PropTypes.bool,
};
