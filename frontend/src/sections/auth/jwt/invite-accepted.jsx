import React, { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Link from "@mui/material/Link";
import LoadingButton from "@mui/lab/LoadingButton";
import InputAdornment from "@mui/material/InputAdornment";
import IconButton from "@mui/material/IconButton";
import Button from "@mui/material/Button";
import { Alert, Box, CircularProgress } from "@mui/material";
import { paths } from "src/routes/paths";
import { RouterLink } from "src/routes/components";
import Iconify from "src/components/iconify";
import { zodResolver } from "@hookform/resolvers/zod";
import { ResetPasswordSchema } from "./validation";
import { useMutation } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import { useSnackbar } from "src/components/snackbar";
import { useNavigate, useLocation } from "react-router-dom";
import { useParams } from "src/routes/hooks";
import { useAuthContext } from "src/auth/hooks";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import RightSectionAuth from "./RightSectionAuth";
import { redirectToLoginWithNotice } from "./password-success-notice";

export default function InviteAcceptedPage() {
  const [showPassword, setShowPassword] = useState({
    password: false,
    confirmPassword: false,
  });
  const [errorMsg, setErrorMsg] = useState("");
  const [tokenStatus, setTokenStatus] = useState("loading"); // "loading" | "valid" | "invalid" | "wrong_user"
  // The server's own sentence for a link from before an update, shown as is.
  const [outdatedMsg, setOutdatedMsg] = useState("");
  const { enqueueSnackbar } = useSnackbar();
  const { uuid, token } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { login, logout } = useAuthContext();

  const [preview, setPreview] = useState(null);
  const orgName = preview?.org_name || location.state?.orgName || "";

  // Validate invite token on mount
  useEffect(() => {
    let cancelled = false;

    const validateToken = async () => {
      try {
        const response = await axiosInstance.get(
          endpoints.invite.accept_invitation(uuid, token),
        );
        if (!cancelled) {
          setPreview(response.data);
          setTokenStatus("valid");
        }
      } catch (error) {
        if (!cancelled) {
          // Check if this is a "wrong user" error
          if (error?.code === "authenticated_user_mismatch") {
            setTokenStatus("wrong_user");
            setErrorMsg(
              error?.error ||
                "You are logged in as a different user. Please logout first.",
            );
          } else if (error?.code === "invitation_link_outdated") {
            setOutdatedMsg(
              typeof error?.result === "string" ? error.result : error?.message,
            );
            setTokenStatus("invalid");
          } else {
            setTokenStatus("invalid");
          }
        }
      }
    };

    validateToken();

    return () => {
      cancelled = true;
    };
  }, [uuid, token]);

  const defaultValues = {
    newPassword: "",
    repeatPassword: "",
  };

  const handleShowPassword = (name) => {
    setShowPassword((pre) => ({
      ...pre,
      [name]: !pre[name],
    }));
  };

  const { handleSubmit, control, watch, trigger } = useForm({
    mode: "onChange",
    defaultValues,
    resolver: zodResolver(ResetPasswordSchema),
  });

  // The submit stays busy while the page leaves, so a used link cannot be
  // submitted a second time.
  const [leaving, setLeaving] = useState(false);
  const { mutate: setNewPassword, isPending } = useMutation({
    mutationFn: (body) =>
      axiosInstance.post(
        endpoints.invite.accept_invitation(uuid, token),
        preview?.requires_password === false
          ? {}
          : {
              new_password: body.newPassword,
              repeat_password: body.repeatPassword,
            },
      ),
    onSuccess: async (response) => {
      setLeaving(true);
      try {
        await login(response);
        window.location.replace(
          response?.data?.is_first_login
            ? paths.auth.jwt.setup_org
            : paths.dashboard.root,
        );
      } catch {
        redirectToLoginWithNotice("invite", enqueueSnackbar, navigate);
      }
    },
    meta: { errorHandled: true },
    onError: (error) => {
      setErrorMsg(
        typeof error?.result === "string"
          ? error.result
          : error?.error || "An unexpected error occurred.",
      );
    },
  });

  const onSubmit = handleSubmit(async (data) => {
    setErrorMsg("");
    setNewPassword(data);
  });

  const renderHead = (
    <Stack sx={{ mb: 4 }}>
      <Typography
        fontWeight="fontWeightSemiBold"
        sx={{
          fontSize: "24px",
          color: "text.primary",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        Set Your Password
      </Typography>
      {orgName && (
        <Typography
          fontWeight="fontWeightRegular"
          sx={{
            fontSize: "16px",
            color: "text.secondary",
            fontFamily: "Inter",
            lineHeight: "24px",
            mt: 1,
          }}
        >
          Welcome to {orgName}! Set a password to get started.
        </Typography>
      )}
    </Stack>
  );

  const renderForm = (
    <Stack spacing={3} maxWidth="440px">
      <Typography
        variant="m3"
        fontWeight="fontWeightMedium"
        fontFamily="Inter"
        lineHeight="24px"
      >
        Please set your password. The password should have at least 8 characters
        with at least 1 letter and 1 number or special character
      </Typography>
      <FormTextFieldV2
        size="small"
        fullWidth
        control={control}
        placeholder="Enter your password"
        fieldName="newPassword"
        label="Password"
        onChange={() => {
          if (watch("repeatPassword")) trigger("repeatPassword");
        }}
        type={showPassword.password ? "text" : "password"}
        InputProps={{
          endAdornment: (
            <InputAdornment position="end">
              <IconButton
                onClick={() => handleShowPassword("password")}
                edge="end"
              >
                <Iconify
                  icon={
                    showPassword.password
                      ? "solar:eye-bold"
                      : "solar:eye-closed-bold"
                  }
                />
              </IconButton>
            </InputAdornment>
          ),
        }}
      />
      <FormTextFieldV2
        fullWidth
        size="small"
        control={control}
        fieldName="repeatPassword"
        placeholder="Confirm your password"
        label="Confirm Password"
        type={showPassword.confirmPassword ? "text" : "password"}
        InputProps={{
          endAdornment: (
            <InputAdornment position="end">
              <IconButton
                onClick={() => handleShowPassword("confirmPassword")}
                edge="end"
              >
                <Iconify
                  icon={
                    showPassword.confirmPassword
                      ? "solar:eye-bold"
                      : "solar:eye-closed-bold"
                  }
                />
              </IconButton>
            </InputAdornment>
          ),
        }}
      />
      {!!errorMsg && (
        <Alert
          icon={
            <Iconify
              icon="solar:danger-triangle-linear"
              color="status.danger.fg"
            />
          }
          severity="error"
          sx={{
            width: "100%",
          }}
        >
          {errorMsg}
        </Alert>
      )}
      <LoadingButton
        fullWidth
        size="large"
        type="submit"
        variant="contained"
        loading={isPending || leaving}
        color="primary"
      >
        Set Password & Continue
      </LoadingButton>
    </Stack>
  );

  // The accept endpoint refuses a used, cancelled or expired invite with the
  // same answer, and a malformed link with a similar one, so this page cannot
  // tell them apart: one message that is true for each, and the next steps.
  // A link from before an update has its own code, and its sentence from the
  // server is shown as is in place of that message.
  const renderTokenInvalid = (
    <Stack sx={{ maxWidth: "440px" }} spacing={3}>
      <Typography
        component="h1"
        fontWeight="fontWeightSemiBold"
        sx={{
          fontSize: "24px",
          color: "text.primary",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        This invite link no longer works
      </Typography>
      <Alert
        icon={
          <Iconify
            icon="solar:danger-triangle-linear"
            color="status.danger.fg"
          />
        }
        severity="error"
        sx={{
          width: "100%",
        }}
      >
        {outdatedMsg ||
          "It may have been used already, cancelled, or it may have expired."}
      </Alert>
      <Typography
        variant="body2"
        sx={{
          color: "text.secondary",
          fontFamily: "Inter",
        }}
      >
        If you already accepted this invite, sign in. Otherwise, ask the person
        who invited you to send it again from Settings &gt; Members.
      </Typography>
      <Button
        component={RouterLink}
        href={paths.auth.jwt.login}
        fullWidth
        size="large"
        variant="contained"
        color="primary"
      >
        Sign in
      </Button>
      <Link
        component={RouterLink}
        href={paths.auth.jwt["forget-password"]}
        variant="subtitle2"
        color="primary"
        underline="hover"
      >
        Reset your password
      </Link>
    </Stack>
  );

  const renderLoading = (
    <Stack spacing={2} alignItems="center" sx={{ py: 10 }}>
      <CircularProgress size={32} />
      <Typography
        fontWeight="fontWeightMedium"
        sx={{
          fontSize: "12px",
          color: "text.secondary",
          fontFamily: "Inter",
        }}
      >
        Validating invite link...
      </Typography>
    </Stack>
  );

  const handleLogoutAndRetry = async () => {
    try {
      await logout();
      // After logout, reload the page to retry the invitation
      window.location.reload();
    } catch {
      // If logout fails, just redirect to login
      window.location.href = "/auth/jwt/login";
    }
  };

  const renderWrongUser = (
    <Stack sx={{ maxWidth: "440px" }} spacing={3}>
      <Typography
        fontWeight="fontWeightSemiBold"
        sx={{
          fontSize: "24px",
          color: "text.primary",
          fontFamily: "Inter",
          lineHeight: "36px",
        }}
      >
        Wrong Account
      </Typography>
      <Alert
        icon={
          <Iconify icon="solar:danger-triangle-linear" color="warning.main" />
        }
        severity="warning"
        sx={{
          width: "100%",
        }}
      >
        {errorMsg}
      </Alert>
      <Typography
        variant="body2"
        sx={{
          color: "text.secondary",
          fontFamily: "Inter",
        }}
      >
        This invitation is for a different account. Please logout and try again
        with the correct account.
      </Typography>
      <Button
        fullWidth
        size="large"
        variant="contained"
        color="primary"
        onClick={handleLogoutAndRetry}
      >
        Logout & Try Again
      </Button>
    </Stack>
  );

  const renderPageContent = () => {
    if (tokenStatus === "loading") return renderLoading;
    if (tokenStatus === "invalid") return renderTokenInvalid;
    if (tokenStatus === "wrong_user") return renderWrongUser;
    if (preview?.requires_password === false) {
      return (
        <Stack spacing={3} maxWidth="440px">
          <Typography variant="h4">Join {orgName}</Typography>
          <Typography>Your existing password will not be changed.</Typography>
          {errorMsg && <Alert severity="error">{errorMsg}</Alert>}
          {preview.requires_login ? (
            <Button
              component={RouterLink}
              variant="contained"
              href={`${paths.auth.jwt.login}?returnTo=${encodeURIComponent(location.pathname)}`}
            >
              Sign in to accept invitation
            </Button>
          ) : (
            <LoadingButton
              variant="contained"
              loading={isPending}
              onClick={() => setNewPassword({})}
            >
              Accept invitation
            </LoadingButton>
          )}
        </Stack>
      );
    }
    return (
      <form onSubmit={onSubmit}>
        {renderHead}
        {renderForm}
      </form>
    );
  };

  return (
    // Session replay masks text and input values inside this root.
    <Box
      className={AUTH_REPLAY_MASK_CLASS}
      sx={{ width: "100%", height: "100vh", display: "flex" }}
    >
      <Box
        sx={{
          width: "50%",
          height: "100vh",
          display: "flex",
          justifyContent: "center",
          bgcolor: "background.paper",
          paddingY: "100px",
          overflowY: "auto",
        }}
      >
        <Box sx={{ width: "640px", px: 10, height: "fit-content" }}>
          {renderPageContent()}
        </Box>
      </Box>

      <Box
        sx={{
          width: "50%",
          height: "100%",
          backgroundColor: "background.neutral",
        }}
      >
        <RightSectionAuth />
      </Box>
    </Box>
  );
}
