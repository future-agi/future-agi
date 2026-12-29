import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import { ClosableDialog } from "src/components/custom-dialog";
import FormControl from "@mui/material/FormControl";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import MenuItem from "@mui/material/MenuItem";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import EmptyState from "src/components/empty-state";
import { paths } from "src/routes/paths";
import ConfirmDialog from "../components/ConfirmDialog";
import { gatewayAdminWhere } from "../constants/gatewayAdmin";
import { useGatewayContext } from "../context/useGatewayContext";
import {
  buildConfigPatch,
  isConfigConflict,
  useConfigPatch,
} from "../hooks/useConfigPatch";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { GATEWAY_MONO } from "../utils/fonts";
import DenyListPanels from "./DenyListPanels";
import {
  accessDefaultOf,
  emptyRuleForm,
  formFromRule,
  parseRuleRef,
  ruleFromForm,
  validateRuleForm,
  virtualServerEntries,
  withAccessDefault,
  withRules,
} from "./mcpAccessRules";
import { NamedInRefusalChip, REFUSAL_HIGHLIGHT_SX } from "./RefusalHighlight";
import { SettingsPanel } from "./ui";

const DENY_RULES_PLACE = "in Gateway > Settings > Deny rules";

// A container that carries the deep-link highlight: data-highlighted, an
// accessible cue and a scroll into view.
function Highlightable({ highlighted, testId, children, sx }) {
  const ref = useRef(null);
  useEffect(() => {
    if (highlighted) ref.current?.scrollIntoView?.({ block: "center" });
  }, [highlighted]);
  return (
    <Box
      ref={ref}
      data-testid={testId}
      data-highlighted={highlighted ? "true" : undefined}
      aria-current={highlighted ? "true" : undefined}
      sx={{ ...(highlighted ? REFUSAL_HIGHLIGHT_SX : {}), ...sx }}
    >
      {children}
    </Box>
  );
}

Highlightable.propTypes = {
  highlighted: PropTypes.bool,
  testId: PropTypes.string,
  children: PropTypes.node,
  sx: PropTypes.object,
};

function ToolList({ label, tools }) {
  return (
    <Stack spacing={0.5}>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      {tools.length ? (
        <Stack direction="row" gap={0.5} flexWrap="wrap">
          {tools.map((tool) => (
            <Chip
              key={tool}
              size="small"
              variant="outlined"
              label={tool}
              sx={{ fontFamily: GATEWAY_MONO }}
            />
          ))}
        </Stack>
      ) : (
        <Typography variant="body2" color="text.disabled">
          None
        </Typography>
      )}
    </Stack>
  );
}

ToolList.propTypes = {
  label: PropTypes.string.isRequired,
  tools: PropTypes.array.isRequired,
};

const asList = (value) => (Array.isArray(value) ? value : []);

function appliesTo(rule) {
  const match = rule?.match && typeof rule.match === "object" ? rule.match : {};
  const parts = [
    ["Keys", match.key_ids],
    ["Agents", match.agent_ids],
    ["Users", match.user_ids],
  ]
    .filter(([, ids]) => asList(ids).length > 0)
    .map(([label, ids]) => `${label}: ${ids.join(", ")}`);
  return parts.length ? parts.join("; ") : "Everyone";
}

function RuleDialog({ open, title, initial, saving, onClose, onSave }) {
  const [form, setForm] = useState(initial);
  const [errors, setErrors] = useState({});
  const set = (key) => (event) => {
    setForm((prev) => ({ ...prev, [key]: event.target.value }));
    setErrors({});
  };
  const submit = () => {
    const found = validateRuleForm(form);
    setErrors(found);
    if (Object.keys(found).length === 0) onSave(form);
  };
  const multiline = (key, label, extra = {}) => (
    <TextField
      label={label}
      value={form[key]}
      onChange={set(key)}
      multiline
      minRows={2}
      size="small"
      fullWidth
      error={Boolean(errors[key])}
      helperText={errors[key] || extra.help}
    />
  );
  return (
    <ClosableDialog open={open} onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <FormControl>
            <FormLabel id="rule-applies-to">Applies to</FormLabel>
            <RadioGroup
              row
              aria-labelledby="rule-applies-to"
              value={form.everyone ? "everyone" : "specific"}
              onChange={(event) => {
                setForm((prev) => ({
                  ...prev,
                  everyone: event.target.value === "everyone",
                }));
                setErrors({});
              }}
            >
              <FormControlLabel
                value="everyone"
                control={<Radio />}
                label="Everyone"
              />
              <FormControlLabel
                value="specific"
                control={<Radio />}
                label="Specific callers"
              />
            </RadioGroup>
          </FormControl>
          {!form.everyone && (
            <>
              {errors.match && <Alert severity="error">{errors.match}</Alert>}
              {multiline("keyIds", "Key ids", { help: "One per line." })}
              {multiline("agentIds", "Agent ids", { help: "One per line." })}
              {multiline("userIds", "User ids", { help: "One per line." })}
            </>
          )}
          {errors.tools && <Alert severity="error">{errors.tools}</Alert>}
          {multiline("deny", "Denied tools", {
            help: "One per line, as <server>/<tool>. Globs such as crm/delete_* work.",
          })}
          {multiline("allow", "Allowed tools", {
            help: "One per line. When set, only these tools are allowed.",
          })}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={submit}
          disabled={saving}
        >
          Save rule
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

RuleDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  title: PropTypes.string.isRequired,
  initial: PropTypes.object.isRequired,
  saving: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
};

function DenyRulesSkeleton() {
  return (
    <Stack spacing={2} data-testid="deny-rules-loading">
      <Skeleton variant="rounded" height={96} />
      <Skeleton variant="rounded" height={220} />
    </Stack>
  );
}

// Settings > Deny rules: the MCP access default and each virtual server's
// access rules (editable by an Owner or Admin), then the deny lists.
export default function DenyRulesTab() {
  const [searchParams] = useSearchParams();
  const ruleParam = searchParams.get("rule") || "";
  const vsParam = searchParams.get("vs") || "";
  const listParam = searchParams.get("list") || "";
  const itemParam = searchParams.get("item") || "";

  const { canEdit } = useGatewayAdmin();
  const { gatewayId } = useGatewayContext();
  const { data: config, isLoading, error, refetch } = useOrgConfig();
  const save = useConfigPatch({
    action: "Saving access rules",
    successMessage: "Access rules saved",
  });
  // Each keeps the config it was opened from: a newer read can hold another
  // rule at the same place in the list.
  const [dialog, setDialog] = useState(null);
  const [removal, setRemoval] = useState(null);

  const mcp = useMemo(() => config?.mcp || {}, [config]);
  const servers = useMemo(() => virtualServerEntries(mcp), [mcp]);
  const accessDefault = accessDefaultOf(mcp);
  const ruleIndex = parseRuleRef(ruleParam);
  const defaultHighlighted = ruleParam === "access.default";
  const highlightedServer =
    ruleIndex !== null && vsParam
      ? servers.find((s) => s.slug === vsParam || (s.id && s.id === vsParam))
      : null;

  const push = (from, nextMcp, callbacks) =>
    save.mutate(
      {
        gatewayId,
        patch: buildConfigPatch(from, { ...from, mcp: nextMcp }, ["mcp"]),
        saved: from,
      },
      callbacks,
    );

  // Saves the rules `change` makes of the ones `opened` was opened on.
  const saveRules = (opened, change, close) => {
    const from = opened.config;
    const { rules } = virtualServerEntries(from.mcp).find(
      (s) => s.slug === opened.slug,
    );
    push(from, withRules(from.mcp, opened.slug, change(rules)), {
      onSuccess: close,
      onError: (err) => isConfigConflict(err) && close(),
    });
  };

  if (isLoading) return <DenyRulesSkeleton />;
  if (error) {
    return (
      <Alert
        severity="error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => refetch?.()}
          >
            Try again
          </Button>
        }
      >
        Couldn&apos;t load the org config, so the deny rules can&apos;t be
        shown.
      </Alert>
    );
  }

  const closeDialog = () => setDialog(null);
  const closeRemoval = () => setRemoval(null);

  return (
    <Stack spacing={3} data-testid="deny-rules-tab">
      <Highlightable
        highlighted={defaultHighlighted}
        testId="mcp-access-default"
      >
        <SettingsPanel
          title="MCP access default"
          description="What a caller may do on a virtual server when no access rule names it. Deny when not set."
        >
          <Stack direction="row" alignItems="center" gap={2} flexWrap="wrap">
            {canEdit ? (
              <TextField
                select
                size="small"
                label="Default access"
                value={accessDefault}
                disabled={save.isPending}
                onChange={(event) =>
                  push(config, withAccessDefault(mcp, event.target.value))
                }
                sx={{ minWidth: 200 }}
              >
                <MenuItem value="deny">Deny</MenuItem>
                <MenuItem value="allow">Allow</MenuItem>
              </TextField>
            ) : (
              <>
                <Chip
                  variant="outlined"
                  label={accessDefault === "allow" ? "Allow" : "Deny"}
                  color={accessDefault === "allow" ? "warning" : "default"}
                />
                <Typography variant="body2" color="text.secondary">
                  {gatewayAdminWhere(
                    "change the MCP access default",
                    DENY_RULES_PLACE,
                  )}
                </Typography>
              </>
            )}
            {defaultHighlighted && <NamedInRefusalChip />}
          </Stack>
        </SettingsPanel>
      </Highlightable>

      <SettingsPanel
        testId="mcp-access-rules"
        title="MCP access rules"
        description="Rules for each virtual server, checked in order. A rule can apply to everyone or to named keys, agents or users."
      >
        {!canEdit && (
          <Typography variant="body2" color="text.secondary">
            {gatewayAdminWhere("change the MCP access rules", DENY_RULES_PLACE)}
          </Typography>
        )}
        {servers.length === 0 && (
          <Box data-testid="no-virtual-servers">
            <EmptyState
              variant="no-results"
              icon="solar:server-square-linear"
              title="No virtual servers yet"
              description="Virtual servers are created in Gateway > MCP > Virtual servers. Their access rules appear here."
              action={
                <Button
                  size="small"
                  variant="outlined"
                  href={`${paths.dashboard.gateway.mcp}?tab=virtual`}
                >
                  Open virtual servers
                </Button>
              }
              sx={{ py: 3 }}
            />
          </Box>
        )}
        {servers.map((server, serverIndex) => (
          <Box
            key={server.slug}
            data-testid={`virtual-server-${server.slug}`}
            sx={{
              ...(serverIndex > 0 && {
                borderTop: 1,
                borderColor: "divider",
                pt: 2,
              }),
            }}
          >
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              gap={1}
              sx={{ mb: 1 }}
            >
              <Stack direction="row" alignItems="center" gap={1}>
                <Typography variant="subtitle2">
                  {server.title || server.slug}
                </Typography>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ fontFamily: GATEWAY_MONO }}
                >
                  {server.slug}
                </Typography>
              </Stack>
              {canEdit && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() =>
                    setDialog({
                      config,
                      slug: server.slug,
                      index: null,
                      title: `Add rule to ${server.title || server.slug}`,
                      initial: emptyRuleForm(),
                    })
                  }
                >
                  Add rule
                </Button>
              )}
            </Stack>
            {server.rules.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                No access rules
              </Typography>
            )}
            <Stack>
              {server.rules.map((rule, index) => {
                const highlighted =
                  highlightedServer?.slug === server.slug &&
                  ruleIndex === index;
                return (
                  <Highlightable
                    key={index}
                    highlighted={highlighted}
                    testId={`access-rule-${server.slug}-${index}`}
                    sx={{
                      py: 1.5,
                      ...(index > 0 && {
                        borderTop: 1,
                        borderColor: "divider",
                      }),
                    }}
                  >
                    <Stack
                      direction="row"
                      justifyContent="space-between"
                      alignItems="flex-start"
                      gap={2}
                    >
                      <Stack spacing={1} sx={{ minWidth: 0 }}>
                        <Stack direction="row" alignItems="center" gap={1}>
                          <Typography variant="subtitle2">
                            {`#${index + 1}`}
                          </Typography>
                          <Typography variant="body2">
                            {appliesTo(rule)}
                          </Typography>
                          {highlighted && <NamedInRefusalChip />}
                        </Stack>
                        <ToolList
                          label="Denied tools"
                          tools={asList(rule?.deny)}
                        />
                        <ToolList
                          label="Allowed tools"
                          tools={asList(rule?.allow)}
                        />
                      </Stack>
                      {canEdit && (
                        <Stack direction="row" gap={1} flexShrink={0}>
                          <Button
                            variant="outlined"
                            size="small"
                            onClick={() =>
                              setDialog({
                                config,
                                slug: server.slug,
                                index,
                                title: `Edit rule #${index + 1}`,
                                initial: formFromRule(rule),
                              })
                            }
                          >
                            Edit
                          </Button>
                          <Button
                            variant="outlined"
                            size="small"
                            onClick={() =>
                              setRemoval({ config, slug: server.slug, index })
                            }
                          >
                            Remove
                          </Button>
                        </Stack>
                      )}
                    </Stack>
                  </Highlightable>
                );
              })}
            </Stack>
          </Box>
        ))}
      </SettingsPanel>

      <DenyListPanels
        focusList={listParam || undefined}
        focusItem={itemParam || undefined}
      />

      {dialog && (
        <RuleDialog
          open
          title={dialog.title}
          initial={dialog.initial}
          saving={save.isPending}
          onClose={closeDialog}
          onSave={(form) =>
            saveRules(
              dialog,
              (rules) =>
                dialog.index === null
                  ? [...rules, ruleFromForm(form)]
                  : rules.map((rule, i) =>
                      i === dialog.index ? ruleFromForm(form, rule) : rule,
                    ),
              closeDialog,
            )
          }
        />
      )}
      <ConfirmDialog
        open={Boolean(removal)}
        title={`Remove rule #${(removal?.index ?? 0) + 1}?`}
        message="The rule is removed from this virtual server's access rules and saved now. The rules after it move up one number."
        confirmLabel="Remove rule"
        confirmColor="error"
        isLoading={save.isPending}
        onClose={closeRemoval}
        onConfirm={() =>
          saveRules(
            removal,
            (rules) => rules.filter((_, i) => i !== removal.index),
            closeRemoval,
          )
        }
      />
    </Stack>
  );
}
