import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useAgentVersion, useChangeVersion } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { MONO } from "./format";
import { rejectedOnSave, stillRejected } from "./agentValues";

export default function AgentKeysForm({ agentId, names, onReady, disabled }) {
  const [values, setValues] = useState({});
  const [rejected, setRejected] = useState(null);
  const [error, setError] = useState(null);
  const [versionId, setVersionId] = useState(null);
  const change = useChangeVersion(agentId);
  const saved = useAgentVersion(agentId, versionId, { pollCheck: true });
  const version = versionId ? saved.data : null;
  const told = useRef(null);

  useEffect(() => {
    if (version?.check !== "passed" || told.current === version.id) return;
    told.current = version.id;
    onReady(version);
  }, [version, onReady]);

  const draft = { set: values };
  const checking = !!versionId && (!version || version.check === "pending");
  const failed = version?.check === "failed";
  const busy = disabled || change.isPending || checking;
  const complete = names.every((name) => values[name]?.trim());

  const save = (event) => {
    event.preventDefault();
    if (!complete || busy) return;
    const sent = Object.fromEntries(
      names.map((name) => [name, values[name].trim()]),
    );
    setError(null);
    setRejected(null);
    setVersionId(null);
    change.mutate(
      { kind: "credentials", secret_values: sent },
      {
        onSuccess: (data) => {
          const id = data?.version?.id ?? data?.result?.version?.id;
          if (id) setVersionId(id);
        },
        onError: (e) => {
          const held = rejectedOnSave(e, { set: sent });
          if (held) setRejected(held);
          else setError(errorMessage(e));
        },
      },
    );
  };

  const status = checking
    ? "Saved as a new version. Checking it…"
    : failed
      ? `${version.label} didn't pass its check: ${
          version.checkFailure?.message || "see the agent's Versions tab"
        }`
      : version?.check === "passed"
        ? `${version.label} passed its check.`
        : null;

  return (
    <Box
      component="form"
      onSubmit={save}
      data-testid="agent-keys-form"
      sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="flex-start"
        sx={{
          px: 1.5,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Iconify
          icon="solar:key-linear"
          width={16}
          sx={{ color: "status.danger.fg", flexShrink: 0, mt: 0.25 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            The provider rejected the agent&apos;s keys
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Paste new values. They are saved to the agent as a new version, and
            the build uses it once its check passes.
          </Typography>
        </Box>
      </Stack>
      <Stack spacing={1.25} sx={{ px: 1.5, py: 1.25 }}>
        {names.map((name) => {
          const refused = stillRejected(rejected, draft, name);
          return (
            <Box key={name} data-testid={`agent-key-${name}`}>
              <Typography
                component="label"
                htmlFor={`agent-key-${name}`}
                sx={{
                  display: "block",
                  typography: "s2",
                  fontWeight: 600,
                  fontFamily: MONO,
                  mb: 0.5,
                  overflowWrap: "anywhere",
                }}
              >
                {name}
              </Typography>
              <TextField
                id={`agent-key-${name}`}
                fullWidth
                size="small"
                type="password"
                autoComplete="new-password"
                placeholder={`New value for ${name}`}
                disabled={busy}
                error={refused}
                value={values[name] || ""}
                onChange={(e) =>
                  setValues((current) => ({
                    ...current,
                    [name]: e.target.value,
                  }))
                }
                inputProps={{ spellCheck: false }}
              />
              {refused && (
                <Typography
                  role="alert"
                  sx={{ typography: "s2", color: "status.danger.fg", mt: 0.5 }}
                >
                  The provider rejected this value too. Paste another one.
                </Typography>
              )}
            </Box>
          );
        })}
        {error && (
          <Typography
            role="alert"
            sx={{ typography: "s2", color: "status.danger.fg" }}
          >
            {error}
          </Typography>
        )}
        {status && (
          <Stack direction="row" spacing={1} alignItems="center">
            {checking && <CircularProgress size={12} thickness={5} />}
            <Typography
              role={failed ? "alert" : "status"}
              sx={{
                typography: "s2",
                color: failed ? "status.danger.fg" : "text.secondary",
              }}
            >
              {status}
            </Typography>
          </Stack>
        )}
        <Stack direction="row" justifyContent="flex-end">
          <Button
            type="submit"
            size="small"
            variant="outlined"
            disabled={!complete || busy}
          >
            {change.isPending ? "Saving…" : "Save to the agent and continue"}
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}

AgentKeysForm.propTypes = {
  agentId: PropTypes.string.isRequired,
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  onReady: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
