import { LoadingButton } from "@mui/lab";
import {
  Box,
  Button,
  CircularProgress,
  IconButton,
  InputAdornment,
  Stack,
  Typography,
} from "@mui/material";
import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import { RHFTextField } from "src/components/hook-form";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";

const PasswordSentLogin = ({
  email,
  emailLabel = "Email ID",
  setRegisterSuccess,
  password,
  errorMsg,
  isSubmitting,
}) => {
  const { mutate: handleResendPassword, isPending: isResending } = useMutation({
    mutationFn: (email) =>
      axios.post(endpoints.auth.passwordResetInitiate, {
        email,
      }),
    meta: {
      errorHandled: true,
    },
    onSuccess: () => {
      enqueueSnackbar({
        variant: "success",
        message:
          "Your password has been sent to your registered email address.",
        autoHideDuration: 3000,
      });
    },
    onError: (err) => {
      logger.error("Resending the sign-up password failed", err);
      enqueueSnackbar({
        variant: "error",
        message:
          "We couldn't resend your password, so wait a minute and select Resend again.",
        autoHideDuration: 3000,
      });
    },
  });

  return (
    <Stack
      textAlign={"left"}
      width={"100%"}
      maxWidth={"440px"}
      paddingX={{ xs: 0, sm: 2 }}
      gap={4}
    >
      <Box sx={{ display: "flex", flexDirection: "column" }}>
        <Typography
          fontWeight={"fontWeightSemiBold"}
          sx={{
            fontSize: "24px",
            color: "text.primary",
            fontFamily: "Inter",
            lineHeight: "36px",
          }}
        >
          We sent you a password
        </Typography>
        <Typography
          fontWeight={"fontWeightSemiBold"}
          sx={{
            fontSize: "24px",
            color: "text.secondary",
            maxWidth: "440px",
            width: "100%",
            fontFamily: "Inter",
            lineHeight: "36px",
          }}
        >
          Check your email
        </Typography>
      </Box>
      <Stack spacing={2.5}>
        <Box
          sx={{
            display: "flex",
            border: "1px solid",
            borderColor: "divider",
            flexDirection: "column",
            padding: 2.5,
            backgroundColor: "background.neutral",
            alignItems: "flex-start",
            justifyContent: "center",
            width: "100%",
            minWidth: 0,
            wordBreak: "break-word",
          }}
        >
          <Typography variant="s2" fontWeight={"Medium"}>
            {emailLabel}
          </Typography>
          <Typography variant="m2" fontWeight={"Medium"}>
            {email}
          </Typography>
        </Box>
        <Box
          width={"100%"}
          minWidth={0}
          display={"flex"}
          flexDirection={"column"}
          gap={2}
        >
          <RHFTextField
            name="password"
            label="Password"
            placeholder="Enter password"
            type={password.value ? "text" : "password"}
            autoComplete="current-password"
            sx={{ "& .MuiOutlinedInput-root": { borderRadius: "4px" } }}
            {...(errorMsg && {
              error: true,
              helperText: "Please recheck the password",
            })}
            InputProps={{
              endAdornment: (
                <InputAdornment position="end">
                  <IconButton onClick={password.onToggle} edge="end">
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
            size="small"
          />
          <Typography variant="m3" fontWeight={"fontWeightMedium"}>
            Didn&apos;t receive your password?{" "}
            <Typography
              component={"span"}
              onClick={() => !isResending && handleResendPassword(email)}
              fontWeight={"fontWeightMedium"}
              sx={{
                color: isResending ? "text.disabled" : "primary.main",
                cursor: isResending ? "default" : "pointer",
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                pointerEvents: isResending ? "none" : "auto",
              }}
            >
              {isResending && <CircularProgress size={12} color="inherit" />}
              Resend
            </Typography>
          </Typography>
          <Box sx={{ width: "100%" }}>
            <LoadingButton
              fullWidth
              color="primary"
              size="large"
              variant="contained"
              type="submit"
              loading={isSubmitting}
            >
              Continue
            </LoadingButton>
          </Box>
        </Box>
      </Stack>

      <Button
        sx={{ color: "primary.main" }}
        onClick={() => setRegisterSuccess(false)}
        startIcon={
          <Iconify icon="solar:alt-arrow-left-linear" width={16} height={16} />
        }
      >
        <Typography
          variant="s1.2"
          fontWeight={"Medium"}
          sx={{ paddingRight: 4.5 }}
        >
          Back to sign up
        </Typography>
      </Button>
    </Stack>
  );
};

export default PasswordSentLogin;

PasswordSentLogin.propTypes = {
  email: PropTypes.string.isRequired,
  emailLabel: PropTypes.string,
  password: PropTypes.object,
  setRegisterSuccess: PropTypes.func,
  errorMsg: PropTypes.string,
  isSubmitting: PropTypes.bool,
};
