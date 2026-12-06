import {
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";

const PasswordSentLogin = ({ email, setRegisterSuccess }) => {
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
        message: "We sent a new link to your email address.",
        autoHideDuration: 3000,
      });
    },
    onError: () => {
      enqueueSnackbar({
        variant: "error",
        message: "Could not resend the link. Please try again.",
        autoHideDuration: 3000,
      });
    },
  });

  return (
    <Stack textAlign={"left"} width={"640px"} paddingX={10} gap={4}>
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
          Set your password
        </Typography>
        <Typography
          fontWeight={"fontWeightSemiBold"}
          sx={{
            fontSize: "24px",
            color: "text.secondary",
            maxWidth: "440px",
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
            width: "440px",
          }}
        >
          <Typography variant="s2" fontWeight={"Medium"}>
            Business Email address
          </Typography>
          <Typography variant="m2" fontWeight={"Medium"}>
            {email}
          </Typography>
        </Box>
        <Box width={"440px"} display={"flex"} flexDirection={"column"} gap={2}>
          <Typography variant="m3" color="text.secondary">
            Open the link we sent to this address to set your password.
          </Typography>
          <Typography variant="m3" fontWeight={"fontWeightMedium"}>
            Didn&apos;t receive the link?{" "}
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
  setRegisterSuccess: PropTypes.func,
};
