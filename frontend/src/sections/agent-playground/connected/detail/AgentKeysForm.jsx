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
import CredentialFileInput from "src/sections/simulate/environments/buildDrawer/forms/CredentialFileInput";
import {
  REASON_TEXT,
  VALUE_KIND,
  VALUE_REASON,
} from "src/sections/simulate/environments/buildDrawer/forms/refusedValues";
import { changeBody, rejectedOnSave, stillRejected } from "./agentValues";
import {
  choiceKey,
  missingChoiceText,
} from "src/sections/agent-playground/connect/envChoices";

const CHECK_LIMIT_MS = 3 * 60 * 1000;
const CHECK_OUTCOMES = ["pending", "passed", "failed"];

export default function AgentKeysForm({
  agentId,
  rows,
  onReady,
  disabled,
  savesOn,
  missingOptional = false,
  choiceGroups = [],
  saveLabel = "Save to the agent and continue",
  onSaved,
}) {
  const [values, setValues] = useState({});
  const [files, setFiles] = useState({});
  const [timedOut, setTimedOut] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [rejected, setRejected] = useState(null);
  const [error, setError] = useState(null);
  const [versionId, setVersionId] = useState(null);
  const change = useChangeVersion(agentId);
  const saved = useAgentVersion(agentId, versionId, { pollCheck: !timedOut });
  const version = versionId ? saved.data : null;
  const told = useRef(null);

  useEffect(() => {
    if (!versionId) return undefined;
    const timer = setTimeout(() => setTimedOut(true), CHECK_LIMIT_MS);
    return () => clearTimeout(timer);
  }, [versionId, attempt]);

  useEffect(() => {
    if (version?.check !== "passed" || told.current === version.id) return;
    told.current = version.id;
    onReady?.(version);
  }, [version, onReady]);

  const draft = { set: values };
  const unfinished = !!versionId && (!version || version.check === "pending");
  const unreadable = !!versionId && !version && saved.isError;
  const stalled = unfinished && !unreadable && timedOut;
  const checking = unfinished && !unreadable && !stalled;
  const failed = version?.check === "failed";
  const unknownOutcome =
    !!version && !CHECK_OUTCOMES.includes(String(version.check));
  const recheck = () => {
    setTimedOut(false);
    setAttempt((count) => count + 1);
    saved.refetch();
  };
  const busy = disabled || change.isPending || checking;
  const isFile = (row) => row.kind === VALUE_KIND.FILE;
  const optional = (row) =>
    missingOptional && row.reason === VALUE_REASON.MISSING;
  const filled = (row) =>
    isFile(row) ? !!files[row.name] : !!values[row.name]?.trim();
  const choiceFilled = (name) => !!values[name]?.trim();
  const groupFilled = (group) => group.names.some(choiceFilled);
  const complete =
    rows.every((row) => optional(row) || filled(row)) &&
    choiceGroups.every((group) => missingOptional || groupFilled(group)) &&
    (rows.some(filled) || choiceGroups.some(groupFilled));
  const allRejected =
    rows.length > 0 &&
    !choiceGroups.length &&
    rows.every((row) => row.reason === VALUE_REASON.REJECTED);

  const save = (event) => {
    event.preventDefault();
    if (!complete || busy) return;
    const given = rows.filter(filled);
    const sent = Object.fromEntries([
      ...given
        .filter((row) => !isFile(row))
        .map((row) => [row.name, values[row.name].trim()]),
      ...choiceGroups
        .flatMap((group) => group.names)
        .filter(choiceFilled)
        .map((name) => [name, values[name].trim()]),
    ]);
    const sentFiles = Object.fromEntries(
      given.filter(isFile).map((row) => [row.name, files[row.name]]),
    );
    setError(null);
    setRejected(null);
    setVersionId(null);
    setTimedOut(false);
    change.mutate(changeBody({ set: sent, files: sentFiles, remove: [] }), {
      onSuccess: (data) => {
        const id = data?.version?.id ?? data?.result?.version?.id;
        if (id) setVersionId(id);
        onSaved?.(data);
      },
      onError: (e) => {
        const held = rejectedOnSave(e, { set: sent });
        if (held) setRejected(held);
        else setError(errorMessage(e));
      },
    });
  };

  const trouble = failed || unreadable || stalled || unknownOutcome;
  const statusText = () => {
    if (checking) return "Saved as a new version. Checking it…";
    if (unreadable) {
      return "Saved as a new version, but its check could not be read.";
    }
    if (stalled) {
      return "Saved as a new version. Its check is taking longer than expected.";
    }
    if (unknownOutcome) {
      return `${version.label} was saved, but its check did not finish. See the agent's Versions tab.`;
    }
    if (failed) {
      return `${version.label} didn't pass its check: ${
        version.checkFailure?.message || "see the agent's Versions tab"
      }`;
    }
    if (version?.check === "passed")
      return `${version.label} passed its check.`;
    return null;
  };
  const status = statusText();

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
            {allRejected
              ? "The provider rejected the agent's keys"
              : "Update these values to continue"}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {savesOn ||
              "Paste new values. They are saved to the agent as a new version, and the build uses it once its check passes."}
          </Typography>
        </Box>
      </Stack>
      <Stack spacing={1.25} sx={{ px: 1.5, py: 1.25 }}>
        <Stack
          spacing={1.25}
          data-testid="agent-keys-rows"
          sx={{ maxHeight: 280, overflowY: "auto" }}
        >
          {rows.map((row) => {
            const { name } = row;
            const refused = stillRejected(rejected, draft, name);
            return (
              <Box key={name} data-testid={`agent-key-${name}`}>
                <Stack
                  direction="row"
                  spacing={1}
                  alignItems="baseline"
                  sx={{ mb: 0.5 }}
                >
                  <Typography
                    component="label"
                    htmlFor={`agent-key-${name}`}
                    sx={{
                      typography: "s2",
                      fontWeight: 600,
                      fontFamily: MONO,
                      overflowWrap: "anywhere",
                    }}
                  >
                    {name}
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s2",
                      color: "status.danger.fg",
                      flexShrink: 0,
                    }}
                  >
                    {REASON_TEXT[row.reason]}
                  </Typography>
                </Stack>
                {isFile(row) ? (
                  <CredentialFileInput
                    row={row}
                    file={files[name]}
                    disabled={busy}
                    onFile={(file) =>
                      setFiles((current) => ({ ...current, [name]: file }))
                    }
                  />
                ) : (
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
                )}
                {optional(row) && (
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary", mt: 0.5 }}
                  >
                    Leave it empty if the agent&apos;s Compose file or the test
                    environment supplies it.
                  </Typography>
                )}
                {refused && (
                  <Typography
                    role="alert"
                    sx={{
                      typography: "s2",
                      color: "status.danger.fg",
                      mt: 0.5,
                    }}
                  >
                    The provider rejected this value too. Paste another one.
                  </Typography>
                )}
              </Box>
            );
          })}
          {choiceGroups.map((group) => (
            <Box
              key={choiceKey(group)}
              data-testid={`agent-key-choice-${group.names.join("-")}`}
            >
              <Stack
                direction="row"
                spacing={1}
                alignItems="baseline"
                sx={{ mb: 0.5 }}
              >
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 600,
                    fontFamily: MONO,
                    overflowWrap: "anywhere",
                  }}
                >
                  {missingChoiceText(group)}
                </Typography>
                <Typography
                  sx={{
                    typography: "s2",
                    color: "status.danger.fg",
                    flexShrink: 0,
                  }}
                >
                  {REASON_TEXT[VALUE_REASON.MISSING]}
                </Typography>
              </Stack>
              <Stack spacing={0.75}>
                {group.names.map((name) => (
                  <TextField
                    key={name}
                    id={`agent-key-${name}`}
                    fullWidth
                    size="small"
                    type="password"
                    autoComplete="new-password"
                    placeholder={`New value for ${name}`}
                    disabled={busy}
                    error={stillRejected(rejected, draft, name)}
                    value={values[name] || ""}
                    onChange={(e) =>
                      setValues((current) => ({
                        ...current,
                        [name]: e.target.value,
                      }))
                    }
                    inputProps={{ spellCheck: false, "aria-label": name }}
                  />
                ))}
              </Stack>
              {missingOptional && (
                <Typography
                  sx={{ typography: "s2", color: "text.secondary", mt: 0.5 }}
                >
                  Leave them empty if the agent&apos;s Compose file or the test
                  environment supplies one.
                </Typography>
              )}
            </Box>
          ))}
        </Stack>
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
              role={trouble ? "alert" : "status"}
              sx={{
                typography: "s2",
                color: trouble ? "status.danger.fg" : "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {status}
            </Typography>
            {(unreadable || stalled) && (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={recheck}
                sx={{ flexShrink: 0 }}
              >
                Check again
              </Button>
            )}
          </Stack>
        )}
        <Stack direction="row" justifyContent="flex-end">
          <Button
            type="submit"
            size="small"
            variant="outlined"
            disabled={!complete || busy}
          >
            {change.isPending ? "Saving…" : saveLabel}
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}

AgentKeysForm.propTypes = {
  agentId: PropTypes.string.isRequired,
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      reason: PropTypes.oneOf(Object.values(VALUE_REASON)).isRequired,
      kind: PropTypes.oneOf(Object.values(VALUE_KIND)).isRequired,
    }),
  ).isRequired,
  onReady: PropTypes.func,
  disabled: PropTypes.bool,
  savesOn: PropTypes.string,
  missingOptional: PropTypes.bool,
  choiceGroups: PropTypes.arrayOf(
    PropTypes.shape({
      names: PropTypes.arrayOf(PropTypes.string).isRequired,
      label: PropTypes.string,
    }),
  ),
  saveLabel: PropTypes.string,
  onSaved: PropTypes.func,
};
