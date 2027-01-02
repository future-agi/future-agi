import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Chip,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import { InfoHint } from "../../components/frame";
import SectionTitle from "../components/SectionTitle";
import ApprovalStoreNotice from "../approvals/ApprovalStoreNotice";
import { CALLS_REFUSED, NO_APPROVAL_STORE } from "../approvals/approvalStore";
import {
  approvalForm,
  approvalPatch,
  classifyToolApproval,
} from "./approvalPolicy";

// toolsPreview: the tool candidates with their hints and server trust, or
// undefined while the tool inventory is unknown. Each candidate shows the
// gateway's decision under the policy being edited, before save. An empty
// list says so, rather than showing nothing: no tool can be named yet.
// storeMissing: the gateway has nowhere to keep approvals. A rule cannot be
// switched on then; a saved one is shown with what it does, and can be
// switched off.
export default function ApprovalPolicyFields({
  policy,
  disabled = false,
  storeMissing = false,
  toolsPreview,
  onChange,
}) {
  const [form, setForm] = useState(() => approvalForm(policy));
  const [error, setError] = useState("");
  useEffect(() => {
    setForm(approvalForm(policy));
    setError("");
  }, [policy]);
  const listField = form.require === "listed" ? "tools" : "alsoTools";
  const decisions = useMemo(() => {
    if (!Array.isArray(toolsPreview)) return null;
    const names = form[listField]
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const draft = {
      require: form.require,
      [form.require === "listed" ? "tools" : "also_tools"]: names,
    };
    return toolsPreview.map((tool) => ({
      tool,
      decision: classifyToolApproval({
        policy: draft,
        tool,
        serverTrusted: tool.serverTrusted === true,
      }),
    }));
  }, [toolsPreview, form, listField]);
  const held = (decisions || []).filter((d) => d.decision.requiresApproval);
  const heldReads = held.filter((d) => d.decision.kind === "unreviewed-read");
  const hintsMatter =
    form.require === "destructive" || form.require === "write";
  const saved = policy?.require || "none";
  const refusing = storeMissing && saved !== "none";
  // Only a saved rule refuses calls. One that is not saved does nothing yet.
  const [will, happen] = refusing
    ? ["will", "be refused"]
    : storeMissing
      ? ["would", "need approval"]
      : ["will", "wait for approval"];
  const offered = (value) =>
    !storeMissing || value === "none" || value === saved;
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
        // A rule chosen before the store went away is not saved: there has to
        // be a way back to the saved value.
        disabled={
          disabled ||
          (storeMissing && saved === "none" && form.require === "none")
        }
        onChange={(e) => change("require", e.target.value)}
      >
        <MenuItem value="none">No tools</MenuItem>
        <MenuItem value="listed" disabled={!offered("listed")}>
          Selected tools
        </MenuItem>
        <MenuItem value="write" disabled={!offered("write")}>
          Every tool that is not read-only, and every tool on an unreviewed
          server
        </MenuItem>
        <MenuItem value="destructive" disabled={!offered("destructive")}>
          Destructive tools, and every tool on an unreviewed server
        </MenuItem>
      </TextField>
      {storeMissing && !refusing && (
        <ApprovalStoreNotice>{NO_APPROVAL_STORE}</ApprovalStoreNotice>
      )}
      {refusing && (
        <ApprovalStoreNotice severity="warning">
          {CALLS_REFUSED} An Owner or Admin can choose No tools: the tools then
          run without approval. Or whoever runs this deployment gives the
          gateway a Redis of its own that saves to disk.
        </ApprovalStoreNotice>
      )}
      {hintsMatter && (
        <Alert severity="info">
          Tool hints (read-only, not destructive) count only on servers marked
          Trusted annotations. Every tool on any other server{" "}
          {storeMissing ? "needs" : "waits for"} approval, read-only tools
          included.
        </Alert>
      )}
      {form.require !== "none" && (
        <>
          <TextField
            size="small"
            label={
              form.require === "listed"
                ? "Approval tool patterns"
                : "And these tools (optional)"
            }
            helperText="One server/tool pattern per line, for example mock/delete_file."
            multiline
            minRows={form.require === "listed" ? 2 : 1}
            value={form[listField]}
            disabled={disabled}
            onChange={(e) => change(listField, e.target.value)}
          />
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
          {decisions === null ? (
            <Typography typography="s2" color="text.secondary">
              The tool inventory is not loaded, so which tools will wait for
              approval cannot be shown yet.
            </Typography>
          ) : decisions.length === 0 ? (
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="approval-preview-empty"
            >
              No tool candidate is listed for this virtual server, so which
              tools will wait for approval cannot be shown before save.
            </Typography>
          ) : (
            <Box
              data-testid="approval-preview"
              sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}
            >
              <Typography typography="s2" fontWeight={600}>
                {`${held.length} of ${decisions.length} tool ${decisions.length === 1 ? "candidate" : "candidates"} ${will} ${happen}`}
              </Typography>
              {heldReads.length > 0 && (
                <Alert severity="warning" data-testid="approval-preview-reads">
                  {`Read-only tools on unreviewed servers ${will} also ${happen}: ${heldReads.map((d) => d.tool.ref).join(", ")}.`}
                </Alert>
              )}
              <Box
                component="ul"
                sx={{
                  listStyle: "none",
                  m: 0,
                  p: 0,
                  display: "flex",
                  flexDirection: "column",
                  gap: 0.5,
                  maxHeight: 240,
                  overflow: "auto",
                }}
              >
                {decisions.map(({ tool, decision }) => (
                  <Box
                    component="li"
                    key={tool.ref}
                    data-tool={tool.ref}
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 1,
                      flexWrap: "wrap",
                    }}
                  >
                    <Typography
                      typography="s2"
                      sx={{ overflowWrap: "anywhere" }}
                    >
                      {tool.ref}
                    </Typography>
                    <Chip
                      size="small"
                      variant="outlined"
                      color={decision.requiresApproval ? "warning" : "default"}
                      label={decision.label}
                    />
                  </Box>
                ))}
              </Box>
            </Box>
          )}
          {!storeMissing && (
            <Typography typography="s2" color="text.secondary">
              The agent gets a pending refusal and retries once an Owner or
              Admin decides.
              <InfoHint
                label="About approvals"
                title="It retries with the same tool, arguments, key and run. Once-only approvals allow at most 1 dispatch, even across gateways."
              />
            </Typography>
          )}
        </>
      )}
      {error && <Alert severity="error">{error}</Alert>}
    </Box>
  );
}
ApprovalPolicyFields.propTypes = {
  policy: PropTypes.object,
  disabled: PropTypes.bool,
  storeMissing: PropTypes.bool,
  toolsPreview: PropTypes.arrayOf(
    PropTypes.shape({
      ref: PropTypes.string.isRequired,
      names: PropTypes.arrayOf(PropTypes.string),
      annotations: PropTypes.object,
      serverTrusted: PropTypes.bool,
    }),
  ),
  onChange: PropTypes.func.isRequired,
};
