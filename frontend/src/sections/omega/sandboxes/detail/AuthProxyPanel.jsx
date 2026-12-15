import React, { useCallback, useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import Section from "../components/Section";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";

/**
 * Outbound Egress Firewall & Auth Proxy Inspector backed by the real sandbox auth-proxy API.
 * Never pre-seeds fake rules or pretends in-memory rules are enforced on live container egress.
 */
export default function AuthProxyPanel({ sandbox, caps = null }) {
  const api = useSandboxesApi();
  const authProxyAllowed = isSandboxRouteEnabled(caps, "authProxy");
  const [rules, setRules] = useState([]);
  const [enforced, setEnforced] = useState(false);
  const [loading, setLoading] = useState(true);
  const [unavailableReason, setUnavailableReason] = useState("");
  const [saving, setSaving] = useState(false);
  const [hostPattern, setHostPattern] = useState("");
  const [secretRef, setSecretRef] = useState("");
  const [scheme, setScheme] = useState("bearer");
  const [error, setError] = useState("");

  const applyProxyPayload = (payload) => {
    if (Array.isArray(payload)) {
      setRules(payload);
      setEnforced(payload.enforced === true);
      return;
    }
    if (payload && typeof payload === "object") {
      setRules(Array.isArray(payload.rules) ? payload.rules : []);
      setEnforced(payload.enforced === true);
      return;
    }
    setRules([]);
    setEnforced(false);
  };

  const loadRules = useCallback(
    async (signal) => {
      if (!authProxyAllowed) {
        setRules([]);
        setEnforced(false);
        setLoading(false);
        setUnavailableReason(gatewayRefusalCopy("Outbound auth proxy rules"));
        return;
      }
      if (!sandbox?.id || typeof api?.getAuthProxy !== "function") {
        setRules([]);
        setEnforced(false);
        setLoading(false);
        setUnavailableReason(
          "Auth proxy rules API is not configured on this deployment.",
        );
        return;
      }
      setLoading(true);
      setUnavailableReason("");
      try {
        const result = await api.getAuthProxy(sandbox.id, { signal });
        applyProxyPayload(result);
      } catch (err) {
        if (err?.name === "AbortError") return;
        setRules([]);
        setEnforced(false);
        setUnavailableReason(
          isRouteRefusedByGateway(err)
            ? gatewayRefusalCopy("Outbound auth proxy rules")
            : err?.message ||
                "Outbound auth proxy rules are not available for this sandbox.",
        );
      } finally {
        setLoading(false);
      }
    },
    [api, sandbox?.id, authProxyAllowed],
  );

  useEffect(() => {
    if (sandbox?.state === "destroyed") return undefined;
    const controller = new AbortController();
    loadRules(controller.signal);
    return () => controller.abort();
  }, [loadRules, sandbox?.state]);

  if (sandbox?.state === "destroyed") return null;

  const persistRules = async (nextRules) => {
    if (typeof api?.updateAuthProxy !== "function") {
      setError("Auth proxy write API is not available on this deployment.");
      return false;
    }
    setSaving(true);
    setError("");
    try {
      const saved = await api.updateAuthProxy(sandbox.id, nextRules);
      if (Array.isArray(saved) || (saved && typeof saved === "object")) {
        applyProxyPayload(saved);
      } else {
        setRules(nextRules);
      }
      return true;
    } catch (err) {
      setError(
        err?.message || "Failed to save auth proxy rules to the server.",
      );
      return false;
    } finally {
      setSaving(false);
    }
  };

  const handleAdd = async (event) => {
    event.preventDefault();
    const host = hostPattern.trim();
    const ref = secretRef.trim();
    if (!host || !ref) {
      setError(
        "Provide both an allowed host pattern and a Vault secret reference name.",
      );
      return;
    }
    if (/^(sk-|ghp_|xoxb-|AIza)/.test(ref)) {
      setError(
        "Never paste raw secret values. Reference a Vault secret name instead.",
      );
      return;
    }
    const nextRules = [
      ...rules,
      {
        id: `rule_${Date.now().toString(36)}`,
        hostPattern: host,
        secretRef: ref,
        scheme,
        headerName: scheme === "bearer" ? "Authorization" : "X-API-Key",
      },
    ];
    const ok = await persistRules(nextRules);
    if (ok) {
      setHostPattern("");
      setSecretRef("");
    }
  };

  const handleRemove = async (id) => {
    await persistRules(rules.filter((item) => item.id !== id));
  };

  return (
    <Section
      title="Egress & auth proxy"
      caption="Manage outbound HTTPS credential-injection rules stored by the workspace API for this sandbox."
      testId="sandbox-auth-proxy"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        {loading && (
          <Typography typography="s3" color="text.secondary">
            Loading auth proxy rules...
          </Typography>
        )}

        {!loading && unavailableReason && (
          <Alert severity="info" data-testid="auth-proxy-unavailable">
            {unavailableReason}
          </Alert>
        )}

        {!loading && !unavailableReason && (
          <Alert
            severity={enforced ? "success" : "warning"}
            data-testid="auth-proxy-enforcement-status"
          >
            {enforced
              ? "Active: outbound sandbox HTTPS traffic is routed through the auth proxy and these rules are enforced."
              : "Not enforced on live container egress: rules saved here are held in server memory only (cleared on restart) and are not applied to or injected into outbound container traffic on this runtime."}
          </Alert>
        )}

        {!loading && !unavailableReason && rules.length === 0 && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="auth-proxy-empty"
          >
            No auth proxy injection rules configured for this sandbox.
          </Typography>
        )}

        {!loading && !unavailableReason && rules.length > 0 && (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              overflow: "hidden",
            }}
          >
            {rules.map((rule, idx) => (
              <Box
                key={rule.id || `${rule.hostPattern}-${rule.secretRef}-${idx}`}
                sx={{
                  px: 1.5,
                  py: 1,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  flexWrap: "wrap",
                  gap: 1,
                  borderBottom: idx < rules.length - 1 ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography
                    typography="s2"
                    fontWeight={600}
                    sx={{ fontFamily: "monospace" }}
                  >
                    {rule.hostPattern}
                  </Typography>
                  <Typography typography="s3" color="text.secondary">
                    {rule.scheme} → {rule.headerName} via vault://
                    {rule.secretRef}
                  </Typography>
                </Box>
                <Button
                  size="small"
                  variant="text"
                  color="inherit"
                  disabled={saving}
                  onClick={() => handleRemove(rule.id)}
                >
                  Remove
                </Button>
              </Box>
            ))}
          </Box>
        )}

        {error && <Alert severity="error">{error}</Alert>}

        {!loading && !unavailableReason && (
          <Box
            component="form"
            onSubmit={handleAdd}
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "1.4fr 1.2fr 0.9fr auto" },
              gap: 1,
              alignItems: "center",
            }}
          >
            <TextField
              size="small"
              label="Allowed host"
              placeholder="api.stripe.com"
              value={hostPattern}
              onChange={(e) => setHostPattern(e.target.value)}
            />
            <TextField
              size="small"
              label="Vault secret ref"
              placeholder="STRIPE_API_KEY"
              value={secretRef}
              onChange={(e) => setSecretRef(e.target.value)}
            />
            <TextField
              select
              size="small"
              label="Scheme"
              value={scheme}
              onChange={(e) => setScheme(e.target.value)}
            >
              <MenuItem value="bearer">Bearer</MenuItem>
              <MenuItem value="header">Header</MenuItem>
              <MenuItem value="aws_sigv4">AWS SigV4</MenuItem>
            </TextField>
            <Button
              size="small"
              type="submit"
              variant="outlined"
              color="inherit"
              disabled={saving}
            >
              {saving ? "Saving..." : "Add rule"}
            </Button>
          </Box>
        )}
      </Box>
    </Section>
  );
}

AuthProxyPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
};
