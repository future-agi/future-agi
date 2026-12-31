import React, { useState, useEffect } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Chip,
  Link,
  Stack,
  Switch,
  TextField,
  Typography,
  useTheme,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { replayBlockProps } from "src/utils/replay-block";
import SvgColor from "src/components/svg-color";
import ContentSkeleton from "src/components/content-skeleton";

const ORG_2FA_GRACE_PERIOD_MAX_DAYS = 30;

const MACHINE_KEY_TYPE_LABELS = {
  system: "System",
  coding_agent: "Coding agent",
  rl_trainer: "RL trainer",
};

const MACHINE_KEY_REASON_LABELS = {
  minted_without_2fa: "Minted without 2FA",
  read_without_2fa: "Read without 2FA",
  untraced_history: "Past reads cannot be traced",
};

const OrgTwoFactorPolicySection = ({ onStatusChange }) => {
  const theme = useTheme();
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  const [require2fa, setRequire2fa] = useState(false);
  const [gracePeriodDays, setGracePeriodDays] = useState(7);
  const [hasChanges, setHasChanges] = useState(false);
  const [rotatedKey, setRotatedKey] = useState(null);

  const { data: policy, isLoading: isLoadingPolicy } = useQuery({
    queryKey: ["org-2fa-policy"],
    queryFn: async () => {
      const res = await axios.get(endpoints.orgPolicy.twoFactor);
      return res.data;
    },
  });

  const { data: myStatus } = useQuery({
    queryKey: ["2fa-status"],
    queryFn: async () => {
      const res = await axios.get(endpoints.twoFactor.status);
      return res.data;
    },
  });

  const { data: affectedKeys } = useQuery({
    queryKey: ["org-2fa-affected-keys"],
    queryFn: async () => {
      const res = await axios.get(endpoints.orgPolicy.affectedKeys);
      return res.data;
    },
    enabled: Boolean(policy?.require_2fa),
    retry: false,
  });

  const my2faEnabled = myStatus?.two_factor_enabled || false;

  useEffect(() => {
    if (policy) {
      setRequire2fa(policy.require_2fa || false);
      setGracePeriodDays(policy.require_2fa_grace_period_days ?? 7);
      setHasChanges(false);
    }
  }, [policy]);

  const { mutate: updatePolicy, isPending: isSaving } = useMutation({
    mutationFn: async (data) => {
      const response = await axios.put(endpoints.orgPolicy.twoFactor, {
        require_2fa: data.require2fa,
        require_2fa_grace_period_days: data.gracePeriodDays,
      });
      return response.data;
    },
    onSuccess: () => {
      enqueueSnackbar("Organization security policy updated", {
        variant: "success",
      });
      setHasChanges(false);
      queryClient.invalidateQueries({ queryKey: ["org-2fa-policy"] });
      queryClient.invalidateQueries({ queryKey: ["org-2fa-affected-keys"] });
      onStatusChange();
    },
    onError: (error) => {
      enqueueSnackbar(
        error?.response?.data?.error ||
          error?.message ||
          "Failed to update organization policy",
        { variant: "error" },
      );
    },
  });

  const { mutate: rotateSystemKey, isPending: isRotating } = useMutation({
    mutationFn: async () => {
      const response = await axios.post(endpoints.keys.keys, {});
      return response.data;
    },
    onSuccess: (payload) => {
      setRotatedKey(payload?.data || null);
      enqueueSnackbar("System API key rotated and previous key revoked", {
        variant: "success",
      });
      queryClient.invalidateQueries({ queryKey: ["org-2fa-affected-keys"] });
    },
    onError: (error) => {
      enqueueSnackbar(
        error?.response?.data?.detail ||
          error?.response?.data?.error ||
          error?.message ||
          "Failed to rotate system API key",
        { variant: "error" },
      );
    },
  });

  const handleToggle = (event) => {
    setRequire2fa(event.target.checked);
    setHasChanges(true);
  };

  const handleGracePeriodChange = (event) => {
    const val = parseInt(event.target.value, 10);
    setGracePeriodDays(
      isNaN(val)
        ? 1
        : Math.min(ORG_2FA_GRACE_PERIOD_MAX_DAYS, Math.max(1, val)),
    );
    setHasChanges(true);
  };

  const handleSave = () => {
    updatePolicy({ require2fa, gracePeriodDays });
  };

  const isEnforced = affectedKeys?.status === "enforced";
  const machineKeys = affectedKeys?.machine_keys || [];
  const systemKeyReads = affectedKeys?.system_key_reads || [];
  const hasActiveSystemKey = Boolean(affectedKeys?.has_active_system_key);
  const showMachineKeyReview =
    isEnforced &&
    (machineKeys.length > 0 ||
      systemKeyReads.length > 0 ||
      hasActiveSystemKey ||
      Boolean(rotatedKey));

  if (isLoadingPolicy) {
    return (
      <Box
        sx={{
          width: "100%",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: theme.spacing(1),
          padding: theme.spacing(2),
          backgroundColor: "background.paper",
          display: "flex",
          justifyContent: "center",
        }}
      >
        <ContentSkeleton variant="panel" />
      </Box>
    );
  }

  return (
    <Box
      sx={{
        width: "100%",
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
        Organization Security
      </Typography>
      <Typography
        variant="s2"
        component="div"
        sx={{
          color: "text.secondary",
          fontWeight: "fontWeightRegular",
          marginTop: theme.spacing(0.5),
          marginBottom: theme.spacing(2),
        }}
      >
        Configure security policies for all members of your organization.
      </Typography>

      {/* Require 2FA Toggle */}
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          paddingY: theme.spacing(1),
        }}
      >
        <Box>
          <Typography
            variant="s1"
            component="div"
            sx={{
              color: "text.primary",
              fontWeight: "fontWeightMedium",
            }}
          >
            Require 2FA for all members
          </Typography>
          <Typography
            variant="s2"
            component="div"
            sx={{
              color: "text.secondary",
              fontWeight: "fontWeightRegular",
              marginTop: theme.spacing(0.5),
            }}
          >
            When enabled, all organization members must set up two-factor
            authentication.
          </Typography>
        </Box>
        <Switch
          checked={require2fa}
          onChange={handleToggle}
          color="primary"
          disabled={!my2faEnabled && !require2fa}
        />
      </Box>

      {/* Warning when admin's own 2FA is not enabled */}
      {!my2faEnabled && !require2fa && (
        <Stack
          direction="row"
          alignItems="center"
          width={"max-content"}
          gap={1.5}
          sx={{
            maxWidth: "100%",
            pl: 1.25,
            pr: 1.5,
            py: 1,
            mt: 2,
            backgroundColor: "status.warning.bg",
            borderRadius: 1,
            border: "1px solid",
            borderColor: "status.warning.border",
          }}
        >
          <SvgColor
            src="/assets/icons/ic_failed.svg"
            sx={{
              width: "18px",
              height: "18px",
              color: "status.warning.fg",
            }}
          />
          <Typography
            variant="s2"
            sx={{
              color: "status.warning.fg",
              fontWeight: "fontWeightMedium",
              lineHeight: 1.5,
            }}
          >
            You must enable two-factor authentication on your own account before
            requiring it for the organization.{" "}
            <Link
              component="button"
              onClick={() => navigate("/dashboard/settings/profile-settings")}
              sx={{
                fontWeight: "fontWeightSemiBold",
                verticalAlign: "baseline",
                color: "accent.info",
                textDecoration: "underline",
                cursor: "pointer",
                border: "none",
                background: "none",
                padding: 0,
                "&:hover": {
                  opacity: 0.8,
                },
              }}
            >
              Go to Profile Settings
            </Link>
          </Typography>
        </Stack>
      )}

      {/* Grace Period */}
      {require2fa && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: theme.spacing(2),
            marginTop: theme.spacing(2),
            paddingTop: theme.spacing(2),
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            variant="s1"
            sx={{
              width: "200px",
              color: "text.secondary",
              fontWeight: "fontWeightRegular",
              flexShrink: 0,
            }}
          >
            Grace period (days)
          </Typography>
          <TextField
            type="number"
            value={gracePeriodDays}
            onChange={handleGracePeriodChange}
            size="small"
            inputProps={{ min: 1, max: ORG_2FA_GRACE_PERIOD_MAX_DAYS }}
            sx={{ width: "100px" }}
          />
          <Typography
            variant="s2"
            sx={{
              color: "text.disabled",
              fontWeight: "fontWeightRegular",
            }}
          >
            Members will have this many days to set up 2FA before being locked
            out.
          </Typography>
        </Box>
      )}

      {/* Enforcement review: machine keys created without 2FA and system-key rotation */}
      {showMachineKeyReview && (
        <Box
          sx={{
            marginTop: theme.spacing(2),
            paddingTop: theme.spacing(2),
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="flex-start"
            gap={2}
            flexWrap="wrap"
          >
            <Box>
              <Typography
                variant="s1"
                component="div"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightMedium",
                }}
              >
                Machine keys &amp; system key rotation
              </Typography>
              <Typography
                variant="s2"
                component="div"
                sx={{
                  color: "text.secondary",
                  fontWeight: "fontWeightRegular",
                  marginTop: theme.spacing(0.5),
                }}
              >
                Machine keys are not checked against member 2FA on use. Past
                reads of the organization system key cannot be traced; rotating
                the system key revokes the previous key.
              </Typography>
            </Box>
            {hasActiveSystemKey && (
              <LoadingButton
                loading={isRotating}
                onClick={() => rotateSystemKey()}
                variant="outlined"
                color="warning"
                size="small"
              >
                Rotate system key
              </LoadingButton>
            )}
          </Stack>

          {rotatedKey && (
            // The new key pair: session replay keeps only an empty box.
            <Box
              {...replayBlockProps()}
              sx={{
                mt: 2,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "status.success.border",
                backgroundColor: "status.success.bg",
              }}
            >
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
                gap={1}
              >
                <Typography
                  variant="s2"
                  component="div"
                  sx={{
                    color: "status.success.fg",
                    fontWeight: "fontWeightSemiBold",
                  }}
                >
                  New system API key generated (previous key revoked)
                </Typography>
                <Link
                  component="button"
                  onClick={() => setRotatedKey(null)}
                  sx={{
                    fontWeight: "fontWeightMedium",
                    color: "status.success.fg",
                    textDecoration: "underline",
                    cursor: "pointer",
                    border: "none",
                    background: "none",
                    padding: 0,
                  }}
                >
                  Dismiss
                </Link>
              </Stack>
              <Typography
                variant="s2"
                component="div"
                sx={{
                  color: "status.success.fg",
                  mt: 0.75,
                  fontFamily: "monospace",
                  wordBreak: "break-all",
                }}
              >
                API key: {rotatedKey.api_key}
              </Typography>
              <Typography
                variant="s2"
                component="div"
                sx={{
                  color: "status.success.fg",
                  mt: 0.5,
                  fontFamily: "monospace",
                  wordBreak: "break-all",
                }}
              >
                Secret key: {rotatedKey.secret_key}
              </Typography>
            </Box>
          )}

          {machineKeys.length > 0 && (
            <Stack spacing={1} sx={{ mt: 2 }}>
              <Typography
                variant="s2"
                component="div"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightSemiBold",
                }}
              >
                Machine keys minted or read without 2FA
              </Typography>
              {machineKeys.map((key) => (
                <Stack
                  key={key.id}
                  direction="row"
                  justifyContent="space-between"
                  alignItems="center"
                  gap={1.5}
                  flexWrap="wrap"
                  sx={{
                    p: 1.25,
                    borderRadius: 1,
                    border: "1px solid",
                    borderColor: "divider",
                    backgroundColor: "background.default",
                  }}
                >
                  <Box>
                    <Stack direction="row" alignItems="center" gap={1}>
                      <Typography
                        variant="s2"
                        component="span"
                        sx={{
                          color: "text.primary",
                          fontWeight: "fontWeightMedium",
                        }}
                      >
                        {key.name || key.api_key}
                      </Typography>
                      <Chip
                        size="small"
                        label={MACHINE_KEY_TYPE_LABELS[key.type] || key.type}
                      />
                    </Stack>
                    <Typography
                      variant="s2"
                      component="div"
                      sx={{
                        color: "text.secondary",
                        mt: 0.25,
                      }}
                    >
                      {key.api_key}
                      {" · "}
                      {key.minted_by_email ||
                        key.minted_by_name ||
                        "Unknown creator"}
                    </Typography>
                  </Box>
                  <Typography
                    variant="s2"
                    component="span"
                    sx={{
                      color: "status.warning.fg",
                      fontWeight: "fontWeightMedium",
                    }}
                  >
                    {MACHINE_KEY_REASON_LABELS[key.reason] || key.reason}
                  </Typography>
                </Stack>
              ))}
            </Stack>
          )}

          {systemKeyReads.length > 0 && (
            <Stack spacing={1} sx={{ mt: 2 }}>
              <Typography
                variant="s2"
                component="div"
                sx={{
                  color: "text.primary",
                  fontWeight: "fontWeightSemiBold",
                }}
              >
                Recorded system key reads without 2FA
              </Typography>
              {systemKeyReads.map((read) => (
                <Stack
                  key={read.id}
                  direction="row"
                  justifyContent="space-between"
                  alignItems="center"
                  gap={1.5}
                  flexWrap="wrap"
                  sx={{
                    p: 1.25,
                    borderRadius: 1,
                    border: "1px solid",
                    borderColor: "status.warning.border",
                    backgroundColor: "status.warning.bg",
                  }}
                >
                  <Typography
                    variant="s2"
                    component="span"
                    sx={{
                      color: "status.warning.fg",
                      fontWeight: "fontWeightMedium",
                    }}
                  >
                    {read.user_name || read.user_email || "Unknown user"}
                    {read.user_email && read.user_name
                      ? ` (${read.user_email})`
                      : ""}
                    {" · "}
                    {read.api_key}
                  </Typography>
                  <Typography
                    variant="s2"
                    component="span"
                    sx={{
                      color: "status.warning.fg",
                    }}
                  >
                    {read.read_at}
                  </Typography>
                </Stack>
              ))}
            </Stack>
          )}
        </Box>
      )}

      {/* Save Button */}
      {hasChanges && (
        <Box
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            marginTop: theme.spacing(2),
            paddingTop: theme.spacing(2),
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <LoadingButton
            loading={isSaving}
            onClick={handleSave}
            variant="contained"
            color="primary"
            size="small"
          >
            <Typography variant="s2" fontWeight="fontWeightMedium">
              Save
            </Typography>
          </LoadingButton>
        </Box>
      )}
    </Box>
  );
};

OrgTwoFactorPolicySection.propTypes = {
  onStatusChange: PropTypes.func.isRequired,
};

export default OrgTwoFactorPolicySection;
