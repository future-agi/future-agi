import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import Section from "../components/Section";

const DEFAULT_RULES = [
  {
    id: "rule_gh",
    hostPattern: "api.github.com",
    secretRef: "GITHUB_TOKEN",
    scheme: "bearer",
    headerName: "Authorization",
  },
  {
    id: "rule_openai",
    hostPattern: "api.openai.com",
    secretRef: "OPENAI_API_KEY",
    scheme: "bearer",
    headerName: "Authorization",
  },
];

/**
 * Outbound Egress Firewall & Auth Proxy Inspector.
 * Displays ordered vault secret-reference injection rules (raw secrets never enter the sandbox).
 */
export default function AuthProxyPanel({ sandbox }) {
  const [rules, setRules] = useState(DEFAULT_RULES);
  const [hostPattern, setHostPattern] = useState("");
  const [secretRef, setSecretRef] = useState("");
  const [scheme, setScheme] = useState("bearer");
  const [error, setError] = useState("");

  if (sandbox?.state === "destroyed") return null;

  const handleAdd = (event) => {
    event.preventDefault();
    const host = hostPattern.trim();
    const ref = secretRef.trim();
    if (!host || !ref) {
      setError("Provide both an allowed host pattern and a Vault secret reference name.");
      return;
    }
    if (/^(sk-|ghp_|xoxb-|AIza)/.test(ref)) {
      setError("Never paste raw secret values. Reference a Vault secret name instead.");
      return;
    }
    setRules((prev) => [
      ...prev,
      {
        id: `rule_${Date.now().toString(36)}`,
        hostPattern: host,
        secretRef: ref,
        scheme,
        headerName: scheme === "bearer" ? "Authorization" : "X-API-Key",
      },
    ]);
    setHostPattern("");
    setSecretRef("");
    setError("");
  };

  return (
    <Section
      title="Egress & auth proxy"
      caption="Outbound HTTPS credentials are injected at the Future AGI proxy boundary. Secrets never enter sandbox memory or environment variables."
      testId="sandbox-auth-proxy"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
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
              key={rule.id}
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
                  {rule.scheme} → {rule.headerName} via vault://{rule.secretRef}
                </Typography>
              </Box>
              <Button
                size="small"
                variant="text"
                color="inherit"
                onClick={() =>
                  setRules((prev) => prev.filter((item) => item.id !== rule.id))
                }
              >
                Remove
              </Button>
            </Box>
          ))}
        </Box>

        {error && <Alert severity="error">{error}</Alert>}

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
          <Button size="small" type="submit" variant="outlined" color="inherit">
            Add rule
          </Button>
        </Box>
      </Box>
    </Section>
  );
}

AuthProxyPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
