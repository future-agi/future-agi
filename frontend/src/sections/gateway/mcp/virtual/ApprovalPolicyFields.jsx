import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Chip,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import SectionTitle from "../components/SectionTitle";
import {
  approvalForm,
  approvalPatch,
  classifyToolApproval,
} from "./approvalPolicy";

export default function ApprovalPolicyFields({
  policy,
  disabled = false,
  toolsPreview = [],
  onChange,
}) {
  const [form, setForm] = useState(() => approvalForm(policy));
  const [error, setError] = useState("");
  useEffect(() => {
    setForm(approvalForm(policy));
    setError("");
  }, [policy]);
  const change = (field, value) => {
    if (disabled) return;
    const next = { ...form, [field]: value };
    setForm(next);
    try {
      const patch = approvalPatch(next);
      setError("");
      onChange(patch, "");
    } catch (err) {
      setError(err.message);
      onChange(undefined, err.message);
    }
  };
  const effectivePolicy = {
    require: form.require,
    tools: form.tools
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean),
  };
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <SectionTitle
        title="Tool approvals"
        note="Applied after Save and a successful gateway sync. Choose which tools need review."
        component="h3"
      />
      <TextField
        select
        size="small"
        label="Require approval"
        value={form.require}
        disabled={disabled}
        onChange={(e) => change("require", e.target.value)}
      >
        <MenuItem value="none">No tools</MenuItem>
        <MenuItem value="listed">Selected tools</MenuItem>
        <MenuItem value="write">
          Write and destructive tools (and unreviewed servers)
        </MenuItem>
        <MenuItem value="destructive">
          Destructive tools (and unreviewed servers)
        </MenuItem>
      </TextField>
      {(form.require === "write" || form.require === "destructive") && (
        <Alert severity="info">
          Read-only tool annotations are only trusted on servers with Trusted
          annotations enabled. Tools on unreviewed servers—including read-only
          tools—will also wait for approval until that server is marked trusted.
        </Alert>
      )}
      {form.require !== "none" && (
        <>
          {form.require === "listed" && (
            <TextField
              size="small"
              label="Approval tool patterns"
              helperText="One server/tool pattern per line, for example mock/delete_file."
              multiline
              minRows={2}
              value={form.tools}
              disabled={disabled}
              onChange={(e) => change("tools", e.target.value)}
            />
          )}
          <TextField
            select
            size="small"
            label="Approval validity"
            value={form.validity}
            disabled={disabled}
            onChange={(e) => change("validity", e.target.value)}
          >
            <MenuItem value="once">Once only</MenuItem>
            <MenuItem value="ttl">Reusable until expiry</MenuItem>
          </TextField>
          <TextField
            size="small"
            label="Approval expiry (seconds)"
            value={form.ttl}
            disabled={disabled}
            inputProps={{ inputMode: "numeric" }}
            onChange={(e) => change("ttl", e.target.value)}
          />
          {toolsPreview.length > 0 && (
            <Box
              data-testid="approval-policy-preview"
              sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
            >
              <Typography typography="s2" color="text.secondary">
                Effective tool approval preview
              </Typography>
              {toolsPreview.map((item) => {
                const decision = classifyToolApproval({
                  policy: effectivePolicy,
                  tool: item,
                  serverTrustedAnnotations: Boolean(
                    item.serverTrustedAnnotations,
                  ),
                });
                return (
                  <Stack
                    key={item.fullName || item.name}
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                  >
                    <Typography typography="s2">
                      {item.fullName || item.name}
                    </Typography>
                    <Chip
                      size="small"
                      label={decision.label}
                      color={decision.requiresApproval ? "warning" : "default"}
                      variant="outlined"
                    />
                  </Stack>
                );
              })}
            </Box>
          )}
          <Typography typography="s2" color="text.secondary">
            The agent receives a pending refusal. An Owner or Admin decides,
            then the agent retries the same tool, arguments, key and run.
            Once-only approvals allow at most one dispatch, even across
            gateways.
          </Typography>
        </>
      )}
      {error && <Alert severity="error">{error}</Alert>}
    </Box>
  );
}
ApprovalPolicyFields.propTypes = {
  policy: PropTypes.object,
  disabled: PropTypes.bool,
  toolsPreview: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string,
      fullName: PropTypes.string,
      annotations: PropTypes.object,
      serverTrustedAnnotations: PropTypes.bool,
    }),
  ),
  onChange: PropTypes.func.isRequired,
};
