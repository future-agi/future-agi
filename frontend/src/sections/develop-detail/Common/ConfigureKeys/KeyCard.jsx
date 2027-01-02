import {
  GENERIC_PROVIDER_LOGO,
  localProviderLogo,
} from "src/utils/localProviderLogo";
import { zodResolver } from "@hookform/resolvers/zod";
import { Box, Typography, useTheme } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import axios, { endpoints } from "src/utils/axios";
import { z } from "zod";
import { enqueueSnackbar } from "src/components/snackbar";
import PropTypes from "prop-types";
import { LoadingButton } from "@mui/lab";
import Image from "src/components/image";
import APIKeyForm from "src/components/custom-model-dropdown/APIKeyForm";
import { Icon } from "@iconify/react";
import { ShowComponent } from "src/components/show";
import APIKeyReadOnlyView from "src/components/custom-model-dropdown/APIKeyReadOnlyView";
import Actions from "./Actions";
import { LOGO_WITH_BLACK_BACKGROUND } from "src/components/custom-model-dropdown/common";
import ProviderConfigurationNotice from "src/components/custom-model-dropdown/ProviderConfigurationNotice";
import GatewayConnectedNotice from "src/components/custom-model-dropdown/GatewayConnectedNotice";
import { decisionModelsQueryKey } from "src/api/evaluations/decision-models";
import { invalidateTopicsPricing } from "src/sections/topics/explore/api/topicsKeys";

// Only bundled provider artwork is eligible; unknown identities show an initial.
const ProviderLogo = ({ data }) => {
  const logo = localProviderLogo(data);
  return logo !== GENERIC_PROVIDER_LOGO ? (
    <Image
      src={logo}
      alt={data?.display_name}
      width={25}
      height={25}
      disableThemeFilter={
        !LOGO_WITH_BLACK_BACKGROUND.includes(data?.provider?.toLowerCase())
      }
      style={{ objectFit: "contain" }}
    />
  ) : (
    <Box
      aria-hidden
      sx={{
        width: 25,
        height: 25,
        borderRadius: "6px",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: "action.hover",
        color: "text.secondary",
        fontSize: 11,
        fontWeight: 600,
      }}
    >
      {(data?.display_name || data?.provider || "?").charAt(0).toUpperCase()}
    </Box>
  );
};

ProviderLogo.propTypes = {
  data: PropTypes.object,
};

const extractApiKeySaveError = (error) => {
  const payload = error?.response?.data;
  if (typeof payload === "string" && payload.trim()) {
    return payload.trim();
  }
  const candidate =
    payload?.result ?? payload?.message ?? payload?.error ?? payload?.detail;
  if (typeof candidate === "string" && candidate.trim()) {
    return candidate.trim();
  }
  if (typeof candidate?.message === "string" && candidate.message.trim()) {
    return candidate.message.trim();
  }
  if (typeof error?.message === "string" && error.message.trim()) {
    return error.message.trim();
  }
  return "Failed to validate API key. Please check your key and try again.";
};

const KeyCardComponent = ({ data, onDeleteClick, onKeySaved }) => {
  const theme = useTheme();
  const keyInputId = useId();
  // The server's sentence when it marks the stored key as not valid: shown
  // under the provider's name instead of the saved check.
  const configurationError = data?.configurationError;
  const hasClearedOnceRef = useRef(false);
  const focusTimeoutRef = useRef(null);
  const queryClient = useQueryClient();
  const [openModal, setOpenModal] = useState(false);
  const [verificationStatus, setVerificationStatus] = useState(
    data?.verification_status || null,
  );
  const isNotVerified =
    (verificationStatus ?? data?.verification_status) === "not_verified";
  const [editMode, setEditMode] = useState(false);
  const {
    control,
    reset,
    watch,
    clearErrors,
    setError,
    handleSubmit,
    setValue,
    formState: { isDirty },
    setFocus,
  } = useForm({
    defaultValues: {
      provider: data?.provider ?? "",
      key:
        data.type === "json" &&
        data.maskedKey &&
        typeof data.maskedKey === "object"
          ? JSON.stringify(data.maskedKey, null, 2)
          : data.maskedKey ?? "",
    },
    resolver: zodResolver(
      z.object({
        provider: z.string().min(1, "Provider is required"),
        key: z.string().min(1, "Key is required"),
      }),
    ),
  });

  const keyValue = watch("key");
  const isJsonKey =
    data.type === "json" &&
    (() => {
      try {
        const parsed = JSON.parse(keyValue);
        return typeof parsed === "object" && parsed !== null;
      } catch {
        return false;
      }
    })();

  //   useEffect(() => {
  //   if (data?.provider) {
  //     setValue("provider", data?.provider);
  //   }
  // }, [data?.provider, setValue]);

  useEffect(() => {
    if (!data) return;

    const isJson =
      data.type === "json" &&
      data.maskedKey &&
      typeof data.maskedKey === "object";
    reset({
      key: isJson
        ? JSON.stringify(data.maskedKey, null, 2)
        : data?.maskedKey ?? "",
      provider: data?.provider,
    });
    // Reset the cleared ref when form resets (e.g., after save or data change)
    hasClearedOnceRef.current = false;
  }, [data, reset]);

  const handleSaveError = (error) => {
    const message = extractApiKeySaveError(error);
    setError("key", { type: "server", message });
    enqueueSnackbar(message, { variant: "error" });
  };

  const { mutate: createApiKey, isPending } = useMutation({
    mutationFn: (d) => axios.post(endpoints.develop.apiKey.create, d),
    onSuccess: (res) => {
      const nextStatus =
        res?.data?.result?.verification_status ??
        res?.data?.verification_status ??
        null;
      if (nextStatus) {
        setVerificationStatus(nextStatus);
      }
      enqueueSnackbar(
        nextStatus === "not_verified"
          ? "API Key saved (Not verified)"
          : "API Key created successfully",
        { variant: nextStatus === "not_verified" ? "warning" : "success" },
      );

      queryClient.invalidateQueries({
        queryKey: ["model-list"],
      });
      queryClient.invalidateQueries({ queryKey: ["api-key-status"] });
      queryClient.invalidateQueries({
        queryKey: ["get-started", "first-checks"],
      });
      queryClient.invalidateQueries({ queryKey: decisionModelsQueryKey });
      queryClient.invalidateQueries({ queryKey: ["ask-estimate"] });
      invalidateTopicsPricing(queryClient);
      setEditMode(false);
      hasClearedOnceRef.current = false;
      onKeySaved?.(data.provider);
    },
    onError: handleSaveError,
  });

  const { mutate: updateApiKey, isPending: isUpdatingApiKey } = useMutation({
    mutationFn: (d) => axios.post(endpoints.develop.apiKey.update, d),
    onSuccess: (res) => {
      const nextStatus =
        res?.data?.result?.verification_status ??
        res?.data?.verification_status ??
        null;
      if (nextStatus) {
        setVerificationStatus(nextStatus);
      }
      enqueueSnackbar(
        nextStatus === "not_verified"
          ? "API Key updated (Not verified)"
          : "API Key updated successfully",
        { variant: nextStatus === "not_verified" ? "warning" : "success" },
      );
      queryClient.invalidateQueries({
        queryKey: ["model-list"],
      });
      queryClient.invalidateQueries({ queryKey: ["api-key-status"] });
      queryClient.invalidateQueries({
        queryKey: ["get-started", "first-checks"],
      });
      queryClient.invalidateQueries({ queryKey: decisionModelsQueryKey });
      queryClient.invalidateQueries({ queryKey: ["ask-estimate"] });
      invalidateTopicsPricing(queryClient);
      setEditMode(false);
      hasClearedOnceRef.current = false;
      onKeySaved?.(data.provider);
    },
    onError: handleSaveError,
  });
  const handleFormSubmit = async (formData) => {
    // trackEvent(Events.saveApiClicked, {
    //   [PropertyName.click]: formData?.provider,
    // });

    // Add the hasKey property from the original data
    const submitData = {
      ...formData,
      has_key: data?.hasKey,
    };

    if (data?.hasKey) {
      updateApiKey(submitData);
    } else {
      createApiKey(submitData);
    }
  };

  const handleSubmitData = async (submitData) => {
    // For JSON keys, ensure provider is included from the component's data
    const dataToSubmit = {
      ...submitData,
      provider: submitData?.provider || data?.provider, // Use provider from form or fallback to component data
    };

    // trackEvent(Events.saveApiClicked, {
    //   [PropertyName.click]: dataToSubmit?.provider,
    // });
    if (data?.hasKey) {
      updateApiKey(dataToSubmit);
    } else {
      createApiKey(dataToSubmit);
    }
  };

  const onFocusInput = () => {
    // Clear the masked value on focus, but only once per edit session
    // The ref resets when edit mode changes or form resets
    if (hasClearedOnceRef.current) return;

    clearErrors("key");

    setValue("key", "", { shouldDirty: true });
    hasClearedOnceRef.current = true;

    if (focusTimeoutRef.current) {
      clearTimeout(focusTimeoutRef.current);
    }

    // Defer setFocus to ensure DOM has updated after setValue
    focusTimeoutRef.current = setTimeout(() => {
      setFocus("key");
    }, 0);

    // trackEvent(Events.apiKeyBoxClicked);
  };

  const handleEscapeKey = (event) => {
    if (event.key === "Escape" && editMode) {
      event.preventDefault();
      // Reset form to original values
      const isJson =
        data.type === "json" &&
        data.maskedKey &&
        typeof data.maskedKey === "object";
      reset({
        key: isJson
          ? JSON.stringify(data.maskedKey, null, 2)
          : data?.maskedKey ?? "",
        provider: data?.provider,
      });
      // Clear any form errors
      clearErrors();
      // Exit edit mode
      setEditMode(false);
      // Reset the cleared ref
      hasClearedOnceRef.current = false;
    }
  };

  useEffect(() => {
    return () => {
      if (focusTimeoutRef.current) {
        clearTimeout(focusTimeoutRef.current);
      }
    };
  }, []);

  const wrapperStyles = useMemo(
    () => ({
      border: "1px solid",
      borderColor: "divider",
      backgroundColor: "background.paper",
      borderRadius: "8px",
      padding: theme.spacing(2),
      display: "flex",
      position: "relative",
      flexDirection: "column",
      gap: theme.spacing(2),
    }),
    [theme],
  );

  const formContainerStyles = useMemo(
    () => ({
      display: "flex",
      flexDirection: "column",
      gap: theme.spacing(2),
    }),
    [theme],
  );

  const topRowStyles = useMemo(
    () => ({
      display: "flex",
      flexDirection: "row",
      justifyContent: "space-between",
      alignItems: "center",
      gap: theme.spacing(2),
    }),
    [theme],
  );

  const inputRowStyles = useMemo(
    () => ({
      display: "flex",
      gap: theme.spacing(1.5),
      alignItems: "flex-start",
      flexWrap: "nowrap",
    }),
    [theme],
  );

  const saveButtonStyles = useMemo(
    () => ({
      minWidth: "76px",
      whiteSpace: "nowrap",
      flexShrink: 0,
    }),
    [],
  );

  const isKeyReadOnly = Boolean(!editMode && data?.maskedKey);

  return (
    <Box sx={wrapperStyles}>
      {isJsonKey ? (
        // JSON View (outside form)
        <Box sx={formContainerStyles}>
          {/* Top row: logo + name */}
          <Box sx={topRowStyles}>
            <Box
              sx={{
                flexShrink: 0,
                display: "flex",
                flexDirection: "row",
                alignItems: "center",
                gap: theme.spacing(1),
              }}
            >
              <ProviderLogo data={data} />
              <Typography
                component="div"
                typography="s1"
                color="text.primary"
                fontWeight="fontWeightMedium"
              >
                {data?.display_name}
              </Typography>
            </Box>
            <ShowComponent condition={data?.hasKey && !configurationError}>
              {isNotVerified ? (
                <Typography
                  variant="caption"
                  color="warning.main"
                  data-testid="key-not-verified-badge"
                >
                  Not verified
                </Typography>
              ) : (
                <Icon
                  icon="gg-check-o"
                  width={14}
                  height={14}
                  data-testid="key-verified-check"
                  style={{
                    color: theme.palette.status.success.fg,
                    marginRight: "2px",
                    marginLeft: "0px",
                  }}
                />
              )}
            </ShowComponent>
          </Box>

          <ProviderConfigurationNotice message={configurationError} />
          <GatewayConnectedNotice provider={data} />

          <APIKeyReadOnlyView
            isJsonKey={true}
            showJsonField={data?.hasKey}
            keyValue={data?.maskedKey}
            provider={data}
            onSubmit={handleSubmitData}
            openModal={openModal}
            setOpenModal={setOpenModal}
            onDeleteClick={onDeleteClick}
          />
        </Box>
      ) : (
        // Editable Form View
        <form
          onSubmit={(e) => {
            e.preventDefault();
            e.stopPropagation();
            handleSubmit(handleFormSubmit)();
          }}
        >
          <Box sx={formContainerStyles}>
            {/* Top row: logo + name */}
            <Box sx={topRowStyles}>
              <Box
                sx={{
                  flexShrink: 0,
                  display: "flex",
                  flexDirection: "row",
                  alignItems: "center",
                  gap: theme.spacing(1),
                }}
              >
                <ProviderLogo data={data} />
                <Typography
                  component="div"
                  typography="s1"
                  color="text.primary"
                  fontWeight="fontWeightMedium"
                >
                  {data?.display_name}
                </Typography>
              </Box>
              <ShowComponent
                condition={data?.maskedKey && !editMode && !configurationError}
              >
                {isNotVerified ? (
                  <Typography
                    variant="caption"
                    color="warning.main"
                    data-testid="key-not-verified-badge"
                  >
                    Not verified
                  </Typography>
                ) : (
                  <Icon
                    icon="gg-check-o"
                    width={14}
                    height={14}
                    data-testid="key-verified-check"
                    style={{
                      color: theme.palette.status.success.fg,
                      marginRight: "2px",
                      marginLeft: "0px",
                    }}
                  />
                )}
              </ShowComponent>
            </Box>

            <ProviderConfigurationNotice message={configurationError} />
            <GatewayConnectedNotice provider={data} />

            <Box sx={{ display: "flex", flexDirection: "column", gap: "6px" }}>
              <Typography
                component="label"
                htmlFor={keyInputId}
                variant="body2"
                fontWeight="fontWeightMedium"
                color={isKeyReadOnly ? "text.disabled" : "text.primary"}
              >
                API Key
              </Typography>
              <Box sx={inputRowStyles} data-testid="key-card-input-row">
                <Box sx={{ flexGrow: 1, minWidth: 0 }}>
                  <APIKeyForm
                    id={keyInputId}
                    hiddenLabel
                    control={control}
                    isJsonKey={false}
                    onFocusInput={onFocusInput}
                    onKeyDown={handleEscapeKey}
                    disabled={isKeyReadOnly}
                  />
                </Box>
                {data?.hasKey && !editMode ? (
                  <Actions
                    onEditClick={() => {
                      setEditMode(true);
                      onFocusInput();
                    }}
                    onDeleteClick={onDeleteClick}
                  />
                ) : (
                  <LoadingButton
                    variant="contained"
                    size="medium"
                    color="primary"
                    type="submit"
                    aria-label="save"
                    loading={isPending || isUpdatingApiKey}
                    disabled={!isDirty}
                    sx={saveButtonStyles}
                  >
                    {data?.maskedKey ? "Save" : "Add"}
                  </LoadingButton>
                )}
              </Box>
            </Box>
          </Box>
        </form>
      )}
    </Box>
  );
};

KeyCardComponent.propTypes = {
  data: PropTypes.object,
  onClose: PropTypes.func,
  isFetching: PropTypes.bool,
  onDeleteClick: PropTypes.func,
  onKeySaved: PropTypes.func,
};

const KeyCard = React.memo(KeyCardComponent);
KeyCard.displayName = "KeyCard";

export default KeyCard;
