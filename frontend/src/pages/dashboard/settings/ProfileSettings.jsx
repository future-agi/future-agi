import React, { useEffect, useState } from "react";
import PageHeader from "src/components/page-header";
import { Helmet } from "react-helmet-async";
import Typography from "@mui/material/Typography";
import {
  Box,
  Button,
  DialogContent,
  DialogTitle,
  useTheme,
  Skeleton,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import Tooltip from "@mui/material/Tooltip";
import ProfileInfoModal from "./ProfileInfoModal";
import { ClosableDialog } from "src/components/custom-dialog";
import AccountChangePassword from "src/sections/account/account-change-password";
import { trackEvent, Events } from "src/utils/Mixpanel";
import { enqueueSnackbar } from "notistack";
import { useAuthContext } from "src/auth/hooks";
import Iconify from "src/components/iconify";
import logger from "src/utils/logger";
import { useMutation, useQuery } from "@tanstack/react-query";
import { LoadingButton } from "@mui/lab";
import TotpSection from "src/sections/settings/Security/TotpSection";
import PasskeySection from "src/sections/settings/Security/PasskeySection";
import RecoveryCodesSection from "src/sections/settings/Security/RecoveryCodesSection";
import CredentialsSinceInviteSection from "src/sections/settings/Account/CredentialsSinceInviteSection";
import ContentSkeleton from "src/components/content-skeleton";
import { useNavigate } from "react-router-dom";
import {
  isResetMailUnavailable,
  toResetPath,
} from "src/sections/auth/jwt/reset-link";
import { getRequestErrorMessage } from "src/utils/errorUtils";

// The codes the server refuses too many reset requests with. Any other
// refusal, such as a required second factor, has its own reason.
const RESET_LIMIT_CODES = new Set([
  "AUTH_RATE_LIMITED",
  "LOGIN_PASSWORD_RESET_RATE_LIMITED",
]);

// The wait the server names, in whole minutes; one hour where it names none.
const resetLimitText = (seconds) => {
  const minutes = Math.ceil((seconds || 3600) / 60);
  const wait =
    minutes === 60 ? "1 hour" : `${minutes} minute${minutes === 1 ? "" : "s"}`;
  return `Password reset request limit reached. Please wait ${wait} before trying again.`;
};

// On a phone a row's value goes below its label.
const DETAIL_ROW_SX = {
  display: "flex",
  flexWrap: "wrap",
  justifyContent: "flex-start",
  rowGap: 1,
};
const DETAIL_VALUE_SX = {
  display: "flex",
  justifyContent: "space-between",
  gap: 1,
  flex: "1 1 240px",
  minWidth: 0,
  overflowWrap: "anywhere",
};

const passwordText = ({ hasPassword, signsInWithSso }) => {
  if (signsInWithSso) return "Managed by your identity provider";
  return hasPassword ? "**********" : "Not set";
};

const ProfileSettings = () => {
  const theme = useTheme();
  const navigate = useNavigate();
  const { updateUserData, refreshUser } = useAuthContext();

  const {
    data: twoFaStatus,
    isLoading: is2faLoading,
    refetch: refetch2fa,
  } = useQuery({
    queryKey: ["2fa-status"],
    queryFn: async () => {
      const res = await axios.get(endpoints.twoFactor.status);
      return res.data;
    },
  });
  const [userName, setUserName] = useState("");
  const [userEmail, setUserEmail] = useState("");

  const [openProfileInfoModal, setOpenProfileInfoModal] = useState(false);
  const [openChangePasswordModal, setOpenChangePasswordModal] = useState(false);
  const [refreshData, setRefreshData] = useState(false);
  // Says how long to wait once the server refused one reset request too many.
  const [resetLimit, setResetLimit] = useState("");
  const resetPasswordDisabled = Boolean(resetLimit);
  // What the server allows for this account's password; until the profile is
  // read, a normal password account is assumed.
  const [hasPassword, setHasPassword] = useState(true);
  const [signsInWithSso, setSignsInWithSso] = useState(false);
  const twoFactorEnabled =
    twoFaStatus?.two_factor_enabled ?? twoFaStatus?.twoFactorEnabled;
  const recoveryCodesRemaining =
    twoFaStatus?.recovery_codes_remaining ??
    twoFaStatus?.recoveryCodesRemaining;

  const { mutate: getUserInfo, isPending: isGetUserInfoLoading } = useMutation({
    mutationFn: async () => {
      const response = await axios.get(endpoints.stripe.getUserProfileDetails);
      return response.data;
    },
    onSuccess: (data) => {
      if (updateUserData) {
        updateUserData(data);
      }
      setUserName(data.name);
      setUserEmail(data.email);
      setHasPassword(data.has_password !== false);
      setSignsInWithSso(data.signs_in_with_sso === true);
    },
    onError: (error) => {
      logger.error("Error fetching user info:", error);
    },
  });

  const { mutate: resetPassword, isPending: isResettingPassword } = useMutation(
    {
      mutationFn: () =>
        axios.post(endpoints.auth.passwordResetInitiate, {
          email: userEmail,
        }),
      onSuccess: (response) => {
        const result = response?.data?.result;
        setOpenChangePasswordModal(false);
        // Never log or track the link: it sets the password on the account.
        const resetPath = toResetPath(result?.reset_link);
        if (resetPath) {
          navigate(resetPath, { state: { email: userEmail } });
          return;
        }
        // The server's own words: it may have sent nothing, for example on a
        // self-hosted install without email.
        enqueueSnackbar(
          result?.message ||
            "A link to change your password has been sent to your email",
          {
            variant: isResetMailUnavailable(result?.message)
              ? "warning"
              : "success",
          },
        );
      },
      meta: { errorHandled: true },
      onError: (error) => {
        if (RESET_LIMIT_CODES.has(error?.result?.error_code)) {
          const limit = resetLimitText(error.retryAfterSeconds);
          enqueueSnackbar(limit, { variant: "warning" });
          setOpenChangePasswordModal(false);
          setResetLimit(limit);
        } else {
          enqueueSnackbar(
            getRequestErrorMessage(error, "Failed to send password reset link"),
            { variant: "error" },
          );
        }
      },
    },
  );

  const handleGetUserInfo = () => {
    getUserInfo();
  };

  const handleResetPassword = () => {
    if (resetPasswordDisabled) {
      return;
    }

    trackEvent(Events.restPassClicked);
    resetPassword();
  };

  // The signed-in user carries the second-factor state too: the banner that
  // asks for one, and the block after the grace period, read it from there.
  const handle2faChange = () => {
    refetch2fa();
    refreshUser?.()?.catch((error) => {
      logger.warn("Could not re-read the user after a 2FA change", error);
    });
  };

  useEffect(() => {
    handleGetUserInfo();
  }, [refreshData]);

  return (
    <>
      <Helmet>
        <title>Profile</title>
      </Helmet>
      <Box
        sx={{ display: "flex", flexDirection: "column", gap: theme.spacing(2) }}
      >
        <PageHeader
          title="Profile Details"
          description="Manage your profile details"
          sx={{ mb: 0 }}
        />

        <Box
          data-testid="profile-details"
          sx={{
            width: "670px",
            maxWidth: "100%",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: theme.spacing(1),
            padding: theme.spacing(2),
            backgroundColor: "background.paper",
          }}
        >
          <Box
            sx={{
              ...DETAIL_ROW_SX,
              borderBottom: "1px solid",
              borderColor: "divider",
              paddingBottom: theme.spacing(2.5),
            }}
          >
            <Typography
              variant="s1"
              sx={{
                width: "200px",
                color: "text.primary",
                fontWeight: "fontWeightRegular",
              }}
            >
              Full Name
            </Typography>
            <Box sx={DETAIL_VALUE_SX}>
              <Typography
                variant="s1"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightMedium",
                }}
              >
                {isGetUserInfoLoading ? (
                  <Skeleton
                    animation="wave"
                    variant="text"
                    width={150}
                    height={20}
                  />
                ) : (
                  userName
                )}
              </Typography>
              <Tooltip title="Edit Name">
                <Iconify
                  icon="solar:pen-linear"
                  color="text.primary"
                  onClick={() => {
                    trackEvent(Events.editNameClicked);
                    setOpenProfileInfoModal(true);
                  }}
                  sx={{
                    cursor: "pointer",
                    width: "20px",
                    height: "20px",
                    flexShrink: 0,
                  }}
                />
              </Tooltip>
            </Box>
          </Box>
          <Box
            sx={{
              ...DETAIL_ROW_SX,
              borderBottom: "1px solid",
              borderColor: "background.neutral",
              marginTop: theme.spacing(2.5),
              paddingBottom: theme.spacing(2.5),
            }}
          >
            <Typography
              variant="s1"
              sx={{
                width: "200px",
                color: "text.primary",
                fontWeight: "fontWeightRegular",
              }}
            >
              Email
            </Typography>
            <Box sx={DETAIL_VALUE_SX}>
              <Typography
                variant="s1"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightMedium",
                }}
              >
                {isGetUserInfoLoading ? (
                  <Skeleton
                    animation="wave"
                    variant="text"
                    width={250}
                    height={20}
                  />
                ) : (
                  userEmail
                )}
              </Typography>
              <Box sx={{ width: "30px" }} />
            </Box>
          </Box>
          <Box
            sx={{
              ...DETAIL_ROW_SX,
              marginTop: theme.spacing(2.5),
            }}
          >
            <Typography
              variant="s1"
              sx={{
                width: "200px",
                color: "text.primary",
                fontWeight: "fontWeightRegular",
              }}
            >
              Password
            </Typography>
            <Box sx={{ ...DETAIL_VALUE_SX, flexWrap: "wrap" }}>
              <Typography
                variant="s1"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightMedium",
                }}
              >
                {passwordText({ hasPassword, signsInWithSso })}
              </Typography>

              {/* With single sign-on the server neither changes a password nor
                  mails a reset link. */}
              {!signsInWithSso && (
                <Box
                  sx={{
                    display: "flex",
                    flexWrap: "wrap",
                    gap: theme.spacing(1),
                  }}
                >
                  <Button
                    variant="contained"
                    color="primary"
                    size="small"
                    onClick={() => setOpenChangePasswordModal(true)}
                  >
                    {hasPassword ? "Change Password" : "Set Password"}
                  </Button>
                  <LoadingButton
                    variant="outlined"
                    color="primary"
                    size="small"
                    loading={isResettingPassword}
                    onClick={
                      !resetPasswordDisabled ? handleResetPassword : undefined
                    }
                    sx={{
                      width: "156px",
                      "&:disabled": {
                        color: "common.white",
                        backgroundColor: "action.hover",
                      },
                    }}
                    disabled={resetPasswordDisabled}
                  >
                    <Typography variant="s2" fontWeight={"fontWeightMedium"}>
                      Reset Password
                    </Typography>
                  </LoadingButton>
                </Box>
              )}
            </Box>
          </Box>
        </Box>

        {resetPasswordDisabled && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              width: "670px",
              maxWidth: "100%",
              marginTop: theme.spacing(2),
              backgroundColor: "background.neutral",
              paddingX: theme.spacing(1.5),
              paddingY: theme.spacing(0.5),
              borderRadius: theme.spacing(1),
            }}
          >
            <Iconify
              icon="solar:danger-circle-linear"
              color="status.danger.fg"
              sx={{
                width: "16px",
                height: "16px",
              }}
            />
            <Typography
              variant="s1"
              fontWeight="fontWeightRegular"
              color="text.primary"
              sx={{ marginLeft: "8px" }}
            >
              {resetLimit}
            </Typography>
          </Box>
        )}

        {/* Security Section */}
        <Box sx={{ marginTop: theme.spacing(2) }}>
          <Typography
            sx={{
              typography: "m2",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
            }}
          >
            Security
          </Typography>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightRegular",
              color: "text.secondary",
              marginTop: theme.spacing(0.5),
              marginBottom: theme.spacing(2),
            }}
          >
            Manage two-factor authentication and passkeys
          </Typography>

          {is2faLoading ? (
            <Box
              sx={{
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
                height: "100px",
              }}
            >
              <ContentSkeleton variant="panel" />
            </Box>
          ) : (
            <Box
              sx={{
                display: "flex",
                flexDirection: "column",
                gap: theme.spacing(2),
              }}
            >
              <TotpSection
                totp={twoFaStatus?.methods?.totp}
                onStatusChange={handle2faChange}
              />
              <PasskeySection
                passkey={twoFaStatus?.methods?.passkey}
                onStatusChange={handle2faChange}
              />
              {twoFactorEnabled && (
                <RecoveryCodesSection
                  remaining={recoveryCodesRemaining}
                  hasTotp={twoFaStatus?.methods?.totp?.enabled}
                  hasPassword={hasPassword}
                  onStatusChange={handle2faChange}
                />
              )}
            </Box>
          )}
        </Box>

        <CredentialsSinceInviteSection />

        <ProfileInfoModal
          open={openProfileInfoModal}
          onClose={() => setOpenProfileInfoModal(false)}
          fullName={userName}
          setRefreshData={setRefreshData}
        />

        <ClosableDialog
          open={openChangePasswordModal}
          onClose={() => setOpenChangePasswordModal(false)}
          closeLabel="Close change password dialog"
          maxWidth="sm"
          fullWidth
        >
          <DialogTitle>
            {hasPassword ? "Change Password" : "Set Password"}
          </DialogTitle>
          <DialogContent>
            <AccountChangePassword
              embedded
              hasPassword={hasPassword}
              signsInWithSso={signsInWithSso}
              onRequestLink={
                resetPasswordDisabled ? undefined : handleResetPassword
              }
              requestingLink={isResettingPassword}
              onSuccess={() => {
                setOpenChangePasswordModal(false);
                // Live updates take up the new session's token with the next
                // answer from the API; the old one has just ended.
                handleGetUserInfo();
              }}
            />
          </DialogContent>
        </ClosableDialog>
      </Box>
    </>
  );
};

export default ProfileSettings;
