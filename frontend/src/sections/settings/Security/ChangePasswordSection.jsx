import React, { useState } from "react";
import {
  Alert,
  Box,
  IconButton,
  InputAdornment,
  Stack,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { adoptRefreshCookie, setSession } from "src/auth/context/jwt/utils";
import Iconify from "src/components/iconify";

function extractErrorMessage(error) {
  const payload = error?.response?.data ?? error;
  const candidate =
    payload?.result?.error ||
    payload?.result?.message ||
    (typeof payload?.result === "string" ? payload.result : null) ||
    payload?.error ||
    payload?.message ||
    payload?.detail;
  return typeof candidate === "string" && candidate.trim()
    ? candidate.trim()
    : "Failed to change password. Please try again.";
}

const ChangePasswordSection = () => {
  const theme = useTheme();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");

  const { mutate: submitChangePassword, isPending } = useMutation({
    meta: { errorHandled: true },
    mutationFn: async (payload) => {
      const response = await axios.post(endpoints.auth.changePassword, payload);
      return response.data;
    },
    onSuccess: (data) => {
      const result = data?.result ?? data ?? {};
      if (result.access) {
        setSession(result.access, null);
        if (!result.refresh) {
          adoptRefreshCookie();
        }
      }
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setErrorMessage("");
      enqueueSnackbar(
        result.message ||
          "Password changed successfully. Other sessions have been signed out.",
        { variant: "success" },
      );
    },
    onError: (error) => {
      const message = extractErrorMessage(error);
      setErrorMessage(message);
      enqueueSnackbar(message, { variant: "error" });
    },
  });

  const handleSubmit = (event) => {
    event.preventDefault();
    setErrorMessage("");

    if (!currentPassword) {
      setErrorMessage("Current password is required.");
      return;
    }
    if (newPassword.length < 8) {
      setErrorMessage("New password must be at least 8 characters.");
      return;
    }
    if (newPassword === currentPassword) {
      setErrorMessage(
        "New password must be different from your current password.",
      );
      return;
    }
    if (newPassword !== confirmPassword) {
      setErrorMessage("New passwords do not match.");
      return;
    }

    submitChangePassword({
      current_password: currentPassword,
      new_password: newPassword,
      repeat_password: confirmPassword,
    });
  };

  return (
    <Box
      component="form"
      onSubmit={handleSubmit}
      data-testid="change-password-section"
      sx={{
        width: "100%",
        maxWidth: "670px",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: theme.spacing(1),
        padding: theme.spacing(2),
        backgroundColor: "background.paper",
      }}
    >
      <Typography
        variant="s1"
        component="div"
        sx={{
          fontWeight: "fontWeightSemiBold",
          color: "text.primary",
        }}
      >
        Change Password
      </Typography>
      <Typography
        variant="s2"
        component="div"
        sx={{
          color: "text.secondary",
          marginTop: theme.spacing(0.5),
          marginBottom: theme.spacing(2),
        }}
      >
        Update your account password. Changing your password signs out all other
        active sessions.
      </Typography>

      <Stack spacing={2}>
        {errorMessage && <Alert severity="error">{errorMessage}</Alert>}

        <TextField
          fullWidth
          size="small"
          label="Current Password"
          name="currentPassword"
          type={showCurrent ? "text" : "password"}
          autoComplete="current-password"
          value={currentPassword}
          onChange={(e) => setCurrentPassword(e.target.value)}
          disabled={isPending}
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  aria-label="Toggle current password visibility"
                  onClick={() => setShowCurrent((prev) => !prev)}
                  edge="end"
                  size="small"
                >
                  <Iconify
                    icon={
                      showCurrent ? "solar:eye-bold" : "solar:eye-closed-bold"
                    }
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
        />

        <TextField
          fullWidth
          size="small"
          label="New Password"
          name="newPassword"
          type={showNew ? "text" : "password"}
          autoComplete="new-password"
          value={newPassword}
          onChange={(e) => setNewPassword(e.target.value)}
          disabled={isPending}
          helperText="Minimum 8 characters."
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  aria-label="Toggle new password visibility"
                  onClick={() => setShowNew((prev) => !prev)}
                  edge="end"
                  size="small"
                >
                  <Iconify
                    icon={showNew ? "solar:eye-bold" : "solar:eye-closed-bold"}
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
        />

        <TextField
          fullWidth
          size="small"
          label="Confirm New Password"
          name="confirmPassword"
          type={showConfirm ? "text" : "password"}
          autoComplete="new-password"
          value={confirmPassword}
          onChange={(e) => setConfirmPassword(e.target.value)}
          disabled={isPending}
          InputProps={{
            endAdornment: (
              <InputAdornment position="end">
                <IconButton
                  aria-label="Toggle confirm password visibility"
                  onClick={() => setShowConfirm((prev) => !prev)}
                  edge="end"
                  size="small"
                >
                  <Iconify
                    icon={
                      showConfirm ? "solar:eye-bold" : "solar:eye-closed-bold"
                    }
                  />
                </IconButton>
              </InputAdornment>
            ),
          }}
        />

        <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
          <LoadingButton
            type="submit"
            variant="contained"
            color="primary"
            size="small"
            loading={isPending}
          >
            Update Password
          </LoadingButton>
        </Box>
      </Stack>
    </Box>
  );
};

export default ChangePasswordSection;
