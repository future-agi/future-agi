import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import ListSubheader from "@mui/material/ListSubheader";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";
import { useInRouterContext } from "react-router-dom";
import { RouterLink } from "src/routes/components";

import { PageLink } from "../components/frame";
import ConnectedAccountBadge from "./ConnectedAccountBadge";
import ConnectedAccountTestResult from "./ConnectedAccountTestResult";
import {
  CONNECTED_ACCOUNTS_MANAGE_PATH,
  DEFAULT_TEST_PROMPT,
  TEST_PROMPT_HELP,
  TEST_PROMPT_MAX,
  connectedPlaygroundUrl,
  groupConnectedModels,
  testPromptLength,
  useConnectedTestRun,
} from "./hooks/useConnectedAccountModels";

/**
 * Quick Test for Connected Accounts: pick a model the account(s) expose, edit
 * the prompt (prefilled, never auto-sent), Run Test, and read the reply with
 * its routing evidence. Pass `account` to pin the run to one account.
 */
export default function ConnectedAccountTestDialog({
  open,
  onClose,
  models,
  initialModelKey,
  account,
  initialPrompt = DEFAULT_TEST_PROMPT,
  showManageLink = false,
}) {
  const options = useMemo(
    () => (Array.isArray(models) ? models : []),
    [models],
  );
  const groups = useMemo(() => groupConnectedModels(options), [options]);
  const [modelKey, setModelKey] = useState("");
  const [prompt, setPrompt] = useState(initialPrompt);
  const { running, result, run, reset } = useConnectedTestRun();
  const linkComponent = useInRouterContext() ? RouterLink : "a";

  // Each opening starts clean: the chosen model, the default prompt, no
  // result. Only an opening resets, never a parent re-render mid-test.
  useEffect(() => {
    if (!open) return;
    setModelKey(initialModelKey || "");
    setPrompt(initialPrompt);
    reset();
  }, [open, initialModelKey, initialPrompt, reset]);

  // Models can arrive after opening: keep a valid choice, else the
  // requested model, else the first one offered.
  useEffect(() => {
    if (!open || options.length === 0) return;
    if (options.some((m) => m.id === modelKey)) return;
    const wanted = options.find((m) => m.id === initialModelKey);
    setModelKey((wanted || options[0]).id);
  }, [open, options, modelKey, initialModelKey]);

  const selected = options.find((m) => m.id === modelKey) || null;
  const promptLength = testPromptLength(prompt);
  const promptTooLong = promptLength > TEST_PROMPT_MAX;
  const canRun = Boolean(
    selected && prompt.trim() && !promptTooLong && !running,
  );

  const handleRun = () => {
    if (!canRun) return;
    run({
      provider: selected.provider,
      modelId: selected.modelId,
      prompt,
      accountId: account?.id,
    });
  };

  const handleClose = (...args) => {
    reset();
    onClose?.(...args);
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth="sm"
      fullWidth
      data-testid="connected-account-test-dialog"
    >
      <DialogTitle sx={{ pb: 0.5 }}>
        <Stack direction="row" spacing={1} alignItems="center">
          <Typography component="span" typography="m1">
            {account ? `Test ${account.label}` : "Test a Connected Account"}
          </Typography>
          <ConnectedAccountBadge />
        </Stack>
        <Typography
          component="span"
          typography="s1"
          color="text.secondary"
          sx={{ display: "block", mt: 0.5 }}
        >
          {account
            ? "Sends one real request through this account only."
            : "Sends one real request through your connected accounts, routed by your balancing policy."}
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ pt: "12px !important" }}>
        <Stack spacing={1.5}>
          {options.length === 0 ? (
            <Typography
              typography="s1"
              color="text.secondary"
              data-testid="connected-test-no-models"
            >
              {account
                ? "This account doesn't list any models yet. Use Refresh Models on Connected Accounts, then try again."
                : "No connected account models yet. Connect an account to test it here."}
            </Typography>
          ) : (
            <TextField
              select
              size="small"
              label="Model"
              value={modelKey}
              onChange={(e) => {
                setModelKey(e.target.value);
                reset();
              }}
              SelectProps={{ MenuProps: { sx: { maxHeight: 360 } } }}
              inputProps={{ "data-testid": "connected-test-model-select" }}
            >
              {groups.flatMap((g) => [
                <ListSubheader
                  key={`h-${g.provider}`}
                  sx={{ typography: "s3", lineHeight: "25px" }}
                >
                  {g.providerLabel}
                </ListSubheader>,
                ...g.models.map((m) => (
                  <MenuItem key={m.id} value={m.id} sx={{ typography: "s1" }}>
                    {m.displayName}
                    {!account && m.accountCount > 1
                      ? ` · ${m.accountCount} accounts`
                      : ""}
                  </MenuItem>
                )),
              ])}
            </TextField>
          )}
          <TextField
            label="Prompt"
            size="small"
            multiline
            minRows={3}
            maxRows={8}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            error={promptTooLong}
            helperText={`${promptLength} / ${TEST_PROMPT_MAX} · ${TEST_PROMPT_HELP}`}
            inputProps={{
              "data-testid": "connected-test-prompt",
              maxLength: TEST_PROMPT_MAX,
            }}
          />
          <ConnectedAccountTestResult result={result} />
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 1.5, justifyContent: "space-between" }}>
        <Stack direction="row" alignItems="center" spacing={2}>
          {selected && (
            <PageLink
              component={linkComponent}
              to={connectedPlaygroundUrl(selected, { prompt })}
              onClick={() => handleClose()}
              typography="s2"
              data-testid="connected-test-open-playground"
            >
              Open in Playground
            </PageLink>
          )}
          {showManageLink && (
            <PageLink
              component={linkComponent}
              to={CONNECTED_ACCOUNTS_MANAGE_PATH}
              onClick={() => handleClose()}
              typography="s2"
            >
              Manage
            </PageLink>
          )}
        </Stack>
        <Button
          variant="contained"
          color="primary"
          size="small"
          disabled={!canRun}
          onClick={handleRun}
          data-testid="connected-test-run-btn"
        >
          {running ? "Running…" : "Run Test"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ConnectedAccountTestDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  models: PropTypes.array,
  initialModelKey: PropTypes.string,
  account: PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
  initialPrompt: PropTypes.string,
  showManageLink: PropTypes.bool,
};
