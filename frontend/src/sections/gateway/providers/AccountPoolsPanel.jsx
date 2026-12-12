import React, { useState } from "react";
import {
  Alert, Box, Button, Chip, MenuItem, Stack, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, TextField, Typography,
} from "@mui/material";
import useAccountPools from "./hooks/useAccountPools";

const OAUTH_PROVIDERS = [
  { id: "openai-codex", label: "OpenAI Codex (OAuth)" },
  { id: "anthropic", label: "Anthropic (OAuth)" },
  { id: "gemini", label: "Google Gemini (OAuth)" },
];

export default function AccountPoolsPanel({ onInspectLogs }) {
  const { accounts, loading, error, startOAuth, togglePaused, refreshOAuth, removeAccount } = useAccountPools();
  const [showConnect, setShowConnect] = useState(false);
  const [provider, setProvider] = useState("openai-codex");
  const [label, setLabel] = useState("");
  const [scope, setScope] = useState("personal");
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState("");

  const handleConnect = async () => {
    setSubmitting(true);
    setActionError("");
    try {
      const res = await startOAuth({ provider, label: label.trim() || provider, scope });
      if (res?.authorize_url) window.location.assign(res.authorize_url);
      setShowConnect(false);
      setLabel("");
    } catch (err) {
      setActionError(err?.error?.message || err?.message || "Failed to start OAuth connection.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Stack spacing={2}>
      <Stack direction="row" justifyContent="space-between" alignItems="center">
        <Box>
          <Typography variant="subtitle1">OAuth Connected Accounts</Typography>
          <Typography variant="body2" color="text.secondary">
            Connect provider subscriptions via OAuth (including OpenAI Codex OAuth). Configure raw API keys under Gateway Providers.
          </Typography>
        </Box>
        <Button variant="contained" onClick={() => setShowConnect((v) => !v)}>
          {showConnect ? "Close" : "Connect OAuth Account"}
        </Button>
      </Stack>

      {showConnect && (
        <Box sx={{ p: 2, border: 1, borderColor: "divider", borderRadius: 1 }}>
          <Stack spacing={2}>
            <Typography variant="subtitle2">Connect OAuth Account</Typography>
            <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
              <TextField select size="small" label="OAuth Provider" value={provider} onChange={(e) => setProvider(e.target.value)} fullWidth>
                {OAUTH_PROVIDERS.map((p) => <MenuItem key={p.id} value={p.id}>{p.label}</MenuItem>)}
              </TextField>
              <TextField size="small" label="Label" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. Team Codex Subscription" fullWidth />
              <TextField select size="small" label="Scope" value={scope} onChange={(e) => setScope(e.target.value)} fullWidth>
                <MenuItem value="personal">Personal</MenuItem>
                <MenuItem value="workspace">Workspace</MenuItem>
              </TextField>
            </Stack>
            <Stack direction="row" spacing={1} justifyContent="flex-end">
              <Button size="small" onClick={() => setShowConnect(false)}>Cancel</Button>
              <Button size="small" variant="contained" onClick={handleConnect} disabled={submitting}>Continue with OAuth</Button>
            </Stack>
          </Stack>
        </Box>
      )}

      {error && <Alert severity="error">{error}</Alert>}
      {actionError && <Alert severity="error">{actionError}</Alert>}

      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Account</TableCell>
              <TableCell>Provider</TableCell>
              <TableCell>Scope</TableCell>
              <TableCell>Status</TableCell>
              <TableCell align="right">Actions</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {!loading && accounts.length === 0 ? (
              <TableRow>
                <TableCell colSpan={5}>
                  <Typography variant="body2" color="text.secondary">No OAuth accounts connected yet.</Typography>
                </TableCell>
              </TableRow>
            ) : (
              accounts.map((acc) => (
                <TableRow key={acc.id}>
                  <TableCell>{acc.label || acc.id}</TableCell>
                  <TableCell>{acc.provider}</TableCell>
                  <TableCell><Chip size="small" label={acc.scope || "personal"} variant="outlined" /></TableCell>
                  <TableCell><Chip size="small" color={acc.paused ? "warning" : "success"} label={acc.paused ? "Paused" : "Active"} /></TableCell>
                  <TableCell align="right">
                    <Stack direction="row" spacing={1} justifyContent="flex-end">
                      {onInspectLogs && <Button size="small" onClick={() => onInspectLogs(acc.id)}>Logs</Button>}
                      <Button size="small" onClick={() => refreshOAuth(acc.id)}>Refresh</Button>
                      <Button size="small" onClick={() => togglePaused(acc.id, !acc.paused)}>{acc.paused ? "Resume" : "Pause"}</Button>
                      <Button size="small" color="error" onClick={() => removeAccount(acc.id)}>Disconnect</Button>
                    </Stack>
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </TableContainer>
    </Stack>
  );
}
