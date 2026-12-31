import React, { useContext } from "react";
import PropTypes from "prop-types";
import * as Yup from "yup";
import { useForm } from "react-hook-form";
import { yupResolver } from "@hookform/resolvers/yup";

import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Card from "@mui/material/Card";
import Link from "@mui/material/Link";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import IconButton from "@mui/material/IconButton";
import LoadingButton from "@mui/lab/LoadingButton";
import InputAdornment from "@mui/material/InputAdornment";

import { useBoolean } from "src/hooks/use-boolean";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { adoptRefreshCookie, setSession } from "src/auth/context/jwt/utils";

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
  hasPassword,
  signsInWithSso,
  onRequestLink,
  requestingLink = false,
} = {}) {
  const auth = useContext(AuthContext);
  // Both come from the profile the server sends; unknown means a normal
  // password account, and the server still decides.
  const isSsoUser = Boolean(signsInWithSso ?? auth?.user?.signs_in_with_sso);
  const passwordMissing =
    !isSsoUser && (hasPassword ?? auth?.user?.has_password) === false;
  const { enqueueSnackbar } = useSnackbar();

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
    if (isSsoUser) return;
    try {
      const response = await axios.post(endpoints.auth.changePassword, {
        current_password: data.oldPassword,
        new_password: data.newPassword,
        repeat_password: data.confirmNewPassword,
      });
      const result = response?.data?.result || {};
      if (result.access) {
        setSession(result.access);
        if (!result.refresh) {
          adoptRefreshCookie();
        }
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

  const containerProps = embedded
    ? { component: Box, spacing: 2.5, sx: { pt: 1 } }
    : { component: Card, spacing: 3, sx: { p: 3 } };

  // Signed up with Google, GitHub, Microsoft or a marketplace: there is no
  // current password to ask for, so the emailed link sets the first one.
  if (passwordMissing) {
    return (
      <Stack {...containerProps}>
        <Alert severity="info">
          Your account has no password yet, because you sign in with another
          provider. We can email you a link to set one.
        </Alert>
        {onRequestLink && (
          <LoadingButton
            variant="contained"
            loading={requestingLink}
            onClick={onRequestLink}
            sx={{ ml: "auto" }}
          >
            Email me a link
          </LoadingButton>
        )}
      </Stack>
    );
  }

  return (
    <FormProvider methods={methods} onSubmit={onSubmit}>
      <Stack {...containerProps}>
        {isSsoUser && (
          <Alert severity="info">
            Your account signs in with single sign-on. Manage your password
            through your identity provider.
          </Alert>
        )}

        <RHFTextField
          name="oldPassword"
          type={password.value ? "text" : "password"}
          label="Current Password"
          placeholder="Enter current password"
          disabled={isSsoUser}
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
          disabled={isSsoUser}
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
                icon="solar:info-circle-bold"
                width={14}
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
          disabled={isSsoUser}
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

        {/* Older provider sign-ups were mailed a generated password that few
            people kept, so the form always offers the link as well. */}
        {onRequestLink && !isSsoUser && (
          <Typography variant="s2" color="text.secondary">
            Don&apos;t know your current password?{" "}
            <Link
              component="button"
              type="button"
              variant="s2"
              onClick={onRequestLink}
              disabled={requestingLink}
            >
              Email me a link
            </Link>
          </Typography>
        )}

        <LoadingButton
          type="submit"
          variant="contained"
          loading={isSubmitting}
          disabled={isSsoUser}
          sx={{ ml: "auto" }}
        >
          Change Password
        </LoadingButton>
      </Stack>
    </FormProvider>
  );
}

AccountChangePassword.propTypes = {
  onSuccess: PropTypes.func,
  embedded: PropTypes.bool,
  hasPassword: PropTypes.bool,
  signsInWithSso: PropTypes.bool,
  onRequestLink: PropTypes.func,
  requestingLink: PropTypes.bool,
};
