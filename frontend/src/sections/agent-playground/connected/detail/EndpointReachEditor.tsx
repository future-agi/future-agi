import React, { useEffect, useRef, useState } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { useSnackbar } from "notistack";
import { Controller, useForm, useWatch } from "react-hook-form";
import { z } from "zod";
import {
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useEditAgentConnection } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { endpointUrlErrorOf } from "../../connect/chatTransport";
import {
  endpointTransportOf,
  isEndpointKeyReentryError,
  isSameEndpointOrigin,
} from "./agentConnections";
import { MONO } from "./format";

export interface EndpointReachEditorProps {
  agentId: string;
  currentUrl?: string | null;
  hasStoredKey: boolean;
  onSaved: () => void;
  onCancel: () => void;
}

const SAVE_FAILED = "Couldn't save the endpoint URL.";

const ENDPOINT_FORMS = {
  http: {
    invalidUrl: "Enter a valid http:// or https:// endpoint URL.",
    placeholder: "https://agent.example.com/chat",
  },
  websocket: {
    invalidUrl: "Enter a valid ws:// or wss:// endpoint URL.",
    placeholder: "wss://agent.example.com/chat",
  },
};

const isReachableUrl = (transport: "http" | "websocket", url: string) =>
  Boolean(url) && !endpointUrlErrorOf(transport, url);

const endpointSchema = (
  currentUrl: string | null | undefined,
  keyMayBeStored: boolean,
) => {
  const transport = endpointTransportOf(currentUrl);
  return z
    .object({
      url: z.string().trim(),
      apiKey: z.string().trim(),
      clearKey: z.boolean(),
    })
    .superRefine(({ url, apiKey, clearKey }, ctx) => {
      if (!isReachableUrl(transport, url)) {
        ctx.addIssue({
          code: "custom",
          path: ["url"],
          message: ENDPOINT_FORMS[transport].invalidUrl,
        });
        return;
      }
      const moved = !isSameEndpointOrigin(currentUrl, url);
      if (keyMayBeStored && moved && !clearKey && !apiKey) {
        ctx.addIssue({
          code: "custom",
          path: ["apiKey"],
          message:
            'Enter the API key for this endpoint, or select "Continue without an API key".',
        });
      }
    });
};

/**
 * Inline endpoint URL editor on the Connections tab.
 *
 * The backend preserves a stored API key across path-only edits on the same
 * origin, but refuses to carry a stored key to a different scheme, host, or
 * port unless the key is re-entered (or explicitly cleared with an empty
 * `api_key`).
 */
export default function EndpointReachEditor({
  agentId,
  currentUrl,
  hasStoredKey,
  onSaved,
  onCancel,
}: EndpointReachEditorProps) {
  const { enqueueSnackbar } = useSnackbar();
  const isMounted = useRef(true);
  useEffect(() => {
    isMounted.current = true;
    return () => {
      isMounted.current = false;
    };
  }, []);
  const editConnection = useEditAgentConnection(agentId, {
    onError: (err) => {
      if (isMounted.current) return;
      enqueueSnackbar(errorMessage(err) || SAVE_FAILED, { variant: "error" });
    },
  });

  const [serverRequestedKey, setServerRequestedKey] = useState(false);
  const keyMayBeStored = hasStoredKey || serverRequestedKey;
  const {
    control,
    handleSubmit,
    clearErrors: clearFieldErrors,
    formState: { errors },
  } = useForm({
    resolver: zodResolver(endpointSchema(currentUrl, keyMayBeStored)),
    reValidateMode: "onSubmit",
    defaultValues: { url: currentUrl || "", apiKey: "", clearKey: false },
  });
  const [url, clearKey] = useWatch({ control, name: ["url", "clearKey"] });

  const transport = endpointTransportOf(currentUrl);
  const trimmedUrl = url.trim();
  const needsKeyReentry =
    keyMayBeStored &&
    isReachableUrl(transport, trimmedUrl) &&
    !isSameEndpointOrigin(currentUrl, trimmedUrl);

  const serverError = editConnection.error
    ? errorMessage(editConnection.error) || SAVE_FAILED
    : null;
  const serverNeedsKey =
    Boolean(editConnection.error) &&
    isEndpointKeyReentryError(editConnection.error);
  const bannerError = errors.url?.message ?? serverError;

  const clearErrors = () => {
    clearFieldErrors();
    if (editConnection.error) {
      editConnection.reset();
    }
  };

  const submit = handleSubmit((values) => {
    if (editConnection.isPending) return;

    const payload: { websocket_url: string; api_key?: string } = {
      websocket_url: values.url,
    };
    if (needsKeyReentry) {
      payload.api_key = values.clearKey ? "" : values.apiKey;
    }

    editConnection.mutate(payload, {
      onSuccess: () => {
        const message = !needsKeyReentry
          ? "Endpoint URL saved."
          : values.clearKey
            ? "Endpoint URL saved without an API key."
            : "Endpoint URL and API key saved.";
        enqueueSnackbar(message, { variant: "success" });
        onSaved();
      },
      onError: (err) => {
        if (isEndpointKeyReentryError(err)) {
          setServerRequestedKey(true);
        }
      },
    });
  });

  return (
    <Box component="form" onSubmit={submit} noValidate sx={{ width: "100%" }}>
      <Stack spacing={1.25}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={1}
          alignItems={{ sm: "center" }}
        >
          <Controller
            control={control}
            name="url"
            render={({ field }) => (
              <TextField
                size="small"
                fullWidth
                placeholder={ENDPOINT_FORMS[transport].placeholder}
                value={field.value}
                onBlur={field.onBlur}
                inputRef={field.ref}
                onChange={(e) => {
                  field.onChange(e);
                  clearErrors();
                }}
                error={Boolean(errors.url || (serverError && !serverNeedsKey))}
                disabled={editConnection.isPending}
                inputProps={{
                  "aria-label": "Endpoint URL",
                  "data-testid": "connections-endpoint-input",
                  style: { fontFamily: MONO },
                }}
              />
            )}
          />
          <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
            <Button
              type="submit"
              size="small"
              variant="contained"
              color="primary"
              disabled={editConnection.isPending || !trimmedUrl}
              data-testid="connections-endpoint-save"
            >
              Save
            </Button>
            <Button
              type="button"
              size="small"
              color="inherit"
              disabled={editConnection.isPending}
              onClick={onCancel}
            >
              Cancel
            </Button>
          </Stack>
        </Stack>

        {needsKeyReentry && (
          <Stack spacing={0.5} data-testid="connections-endpoint-key-section">
            <Controller
              control={control}
              name="apiKey"
              render={({ field }) => (
                <TextField
                  size="small"
                  fullWidth
                  label="API key"
                  type="password"
                  autoComplete="new-password"
                  placeholder="Enter API key for the new endpoint"
                  value={field.value}
                  onBlur={field.onBlur}
                  inputRef={field.ref}
                  onChange={(e) => {
                    field.onChange(e);
                    clearErrors();
                  }}
                  error={Boolean(errors.apiKey || serverNeedsKey)}
                  helperText={
                    errors.apiKey?.message ||
                    "Stored API keys aren't carried to a different host, scheme, or port. Re-enter the key to keep authenticating requests."
                  }
                  disabled={editConnection.isPending || clearKey}
                  inputProps={{
                    "aria-label": "API key",
                    "data-testid": "connections-endpoint-api-key-input",
                    style: { fontFamily: MONO },
                  }}
                />
              )}
            />
            <Controller
              control={control}
              name="clearKey"
              render={({ field }) => (
                <FormControlLabel
                  sx={{ ml: -0.5 }}
                  control={
                    <Checkbox
                      size="small"
                      checked={field.value}
                      disabled={editConnection.isPending}
                      onChange={(e) => {
                        field.onChange(e.target.checked);
                        clearErrors();
                      }}
                      inputProps={
                        {
                          "data-testid": "connections-endpoint-clear-key",
                        } as React.InputHTMLAttributes<HTMLInputElement>
                      }
                    />
                  }
                  label={
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      Continue without an API key
                    </Typography>
                  }
                />
              )}
            />
          </Stack>
        )}

        {bannerError && (
          <Typography
            role="alert"
            data-testid="connections-endpoint-error"
            sx={{ typography: "s3", color: "status.danger.fg" }}
          >
            {bannerError}
          </Typography>
        )}
      </Stack>
    </Box>
  );
}
