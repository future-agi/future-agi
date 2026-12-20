import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import ListSubheader from "@mui/material/ListSubheader";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";

import { RouterLink } from "src/routes/components";

import ConnectedAccountBadge from "../providers/ConnectedAccountBadge";
import ConnectedAccountTestResult from "../providers/ConnectedAccountTestResult";
import useConnectedAccountModels, {
  CONNECTED_ACCOUNTS_MANAGE_PATH,
  DEFAULT_TEST_PROMPT,
  connectedModelKey,
  parseConnectedModelKey,
  providerLabelFor,
  useConnectedTestRun,
} from "../providers/hooks/useConnectedAccountModels";

const MAX_HISTORY = 8;

/**
 * Gateway playground for Connected Accounts (?connectedModel=pool:<p>/<m>):
 * chat and compare runs through the user's connected accounts. Every run is
 * a real request the user starts; nothing is sent on load.
 */
export default function ConnectedAccountPlayground({
  modelKey,
  initialPrompt,
}) {
  const [, setParams] = useSearchParams();
  const { connectedModels, groupedByProvider, isLoading } =
    useConnectedAccountModels();
  const parsed = parseConnectedModelKey(modelKey);

  // The link's model stays selectable even before (or without) the list.
  const options = useMemo(() => {
    if (!parsed) return connectedModels;
    const key = connectedModelKey(parsed.provider, parsed.modelId);
    if (connectedModels.some((m) => m.id === key)) return connectedModels;
    return [
      {
        id: key,
        modelId: parsed.modelId,
        provider: parsed.provider,
        providerLabel: providerLabelFor(parsed.provider),
        displayName: parsed.modelId,
        accountCount: 0,
        isConnectedAccount: true,
        unlisted: true,
      },
      ...connectedModels,
    ];
  }, [connectedModels, parsed]);

  const selected =
    options.find(
      (m) =>
        parsed && m.id === connectedModelKey(parsed.provider, parsed.modelId),
    ) || null;
  const [prompt, setPrompt] = useState(initialPrompt || DEFAULT_TEST_PROMPT);
  const [system, setSystem] = useState("");
  const [history, setHistory] = useState([]);
  const { running, result, run, reset } = useConnectedTestRun();

  const pick = (key) => {
    reset();
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("connectedModel", key);
        return next;
      },
      { replace: true },
    );
  };

  const handleRun = async () => {
    if (!selected || !prompt.trim() || running) return;
    const out = await run({
      provider: selected.provider,
      modelId: selected.modelId,
      prompt,
      system,
    });
    if (out) {
      setHistory((h) =>
        [
          {
            at: Date.now(),
            model: selected.displayName,
            provider: selected.providerLabel,
            ...out,
          },
          ...h,
        ].slice(0, MAX_HISTORY),
      );
    }
  };

  const groups = useMemo(() => {
    const unlisted = options.filter((m) => m.unlisted);
    return unlisted.length
      ? [
          { provider: "__link", providerLabel: "From link", models: unlisted },
          ...groupedByProvider,
        ]
      : groupedByProvider;
  }, [options, groupedByProvider]);

  return (
    <Box
      data-testid="connected-account-playground"
      sx={{ width: "100%", maxWidth: 880, mx: "auto", p: 2 }}
    >
      <Stack spacing={2}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          justifyContent="space-between"
          flexWrap="wrap"
          useFlexGap
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography component="h1" typography="m1">
              Playground · Connected Accounts
            </Typography>
            <ConnectedAccountBadge />
          </Stack>
          <Link
            component={RouterLink}
            href={CONNECTED_ACCOUNTS_MANAGE_PATH}
            underline="always"
            typography="s2"
          >
            Manage →
          </Link>
        </Stack>
        <Typography typography="s1" color="text.secondary">
          Runs go through your connected accounts with your balancing policy and
          429 failover.
        </Typography>

        {!parsed && (
          <Alert severity="info">
            That link doesn&apos;t name a connected-account model. Pick one
            below.
          </Alert>
        )}
        {selected?.unlisted && !isLoading && (
          <Alert severity="info" data-testid="connected-playground-unlisted">
            {`${selected.displayName} isn't in your connected accounts' model list right now. A run will say if no account can serve it.`}
          </Alert>
        )}

        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr",
              sm: "minmax(0, 1fr) minmax(0, 2fr)",
            },
            gap: 1.5,
          }}
        >
          <TextField
            select
            size="small"
            label="Connected Accounts model"
            value={selected?.id || ""}
            onChange={(e) => pick(e.target.value)}
            inputProps={{ "data-testid": "connected-playground-model-select" }}
            SelectProps={{ MenuProps: { sx: { maxHeight: 400 } } }}
          >
            {groups.length === 0 && (
              <MenuItem value="" disabled>
                {isLoading
                  ? "Loading connected models…"
                  : "No connected account models yet"}
              </MenuItem>
            )}
            {groups.flatMap((g) => [
              <ListSubheader
                key={`h-${g.provider}`}
                sx={{ typography: "s3", lineHeight: "28px" }}
              >
                {g.providerLabel}
              </ListSubheader>,
              ...g.models.map((m) => (
                <MenuItem key={m.id} value={m.id} sx={{ typography: "s1" }}>
                  {m.displayName}
                </MenuItem>
              )),
            ])}
          </TextField>
          <TextField
            size="small"
            label="System (optional)"
            value={system}
            onChange={(e) => setSystem(e.target.value)}
            inputProps={{ maxLength: 8000 }}
          />
        </Box>
        <TextField
          label="Prompt"
          size="small"
          multiline
          minRows={4}
          maxRows={12}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          inputProps={{
            "data-testid": "connected-playground-prompt",
            maxLength: 8000,
          }}
        />
        <Stack direction="row" justifyContent="flex-end">
          <Button
            variant="contained"
            color="primary"
            size="small"
            disabled={!selected || !prompt.trim() || running}
            onClick={handleRun}
            data-testid="connected-playground-run-btn"
          >
            {running ? "Running…" : "Run"}
          </Button>
        </Stack>

        <ConnectedAccountTestResult result={result} />

        {history.length > 1 && (
          <Box>
            <Typography typography="m3" sx={{ mb: 0.5 }}>
              Recent runs
            </Typography>
            <Table size="small" data-testid="connected-playground-history">
              <TableHead>
                <TableRow>
                  <TableCell>Model</TableCell>
                  <TableCell>Routed account</TableCell>
                  <TableCell align="right">Latency</TableCell>
                  <TableCell align="right">Cache read</TableCell>
                  <TableCell>Result</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {history.map((h) => (
                  <TableRow key={h.at} hover>
                    <TableCell>{`${h.provider} · ${h.model}`}</TableCell>
                    <TableCell>{h.routedAccount?.label || "—"}</TableCell>
                    <TableCell align="right">
                      {h.latencyMs != null ? `${h.latencyMs} ms` : "—"}
                    </TableCell>
                    <TableCell align="right">{`${h.cacheReadTokens ?? 0} tok`}</TableCell>
                    <TableCell>{h.status === "ok" ? "OK" : h.error}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Box>
        )}
      </Stack>
    </Box>
  );
}

ConnectedAccountPlayground.propTypes = {
  modelKey: PropTypes.string,
  initialPrompt: PropTypes.string,
};
