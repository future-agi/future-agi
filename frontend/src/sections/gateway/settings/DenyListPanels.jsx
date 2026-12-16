import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { Icon } from "@iconify/react";

import ConfirmDialog from "../components/ConfirmDialog";
import { gatewayAdminWhere } from "../constants/gatewayAdmin";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useConfigPatch } from "../hooks/useConfigPatch";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { SettingsPanel } from "./ui";
import {
  DENY_LISTS,
  DENY_LIST_KEYS,
  denyListEntries,
  denyListPatch,
  validateDenyEntry,
} from "./denyLists";

const DENY_RULES_PLACE = "in Gateway > Settings > Deny rules";

const DESCRIPTIONS = {
  "tool_policy.deny":
    "Tools the gateway never lets through, by exact name (tool_policy.deny). The same list appears in Org config > Security.",
  "managed_models.deny_models":
    "Future AGI managed models the gateway refuses (managed_models.deny_models). An entry is a pattern: * matches any run of characters. Deny wins over allow, and denying a base model also denies its variants.",
  "managed_models.deny_vendors":
    "Vendors whose Future AGI managed models the gateway refuses (managed_models.deny_vendors). An entry is a pattern: * matches any run of characters. Deny wins over allow.",
};

// What the tool policy is set to, shown for context only: the list is applied
// while the policy is on, by removing the tool or refusing the request.
function ToolPolicyState({ toolPolicy }) {
  const on = toolPolicy?.enabled === true;
  const action =
    (toolPolicy?.default_action || toolPolicy?.defaultAction) === "reject"
      ? "reject"
      : "strip";
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      data-testid="tool-policy-state"
    >
      {on
        ? `Tool policy is on. Default action: ${action} (${
            action === "reject"
              ? "a request with a denied tool is refused"
              : "a denied tool is removed from the request"
          }).`
        : "Tool policy is off. The gateway applies this list only when the tool policy is on."}
    </Typography>
  );
}

ToolPolicyState.propTypes = { toolPolicy: PropTypes.object };

function DenyListPanel({ listKey, config, focused, focusItem, canEdit, save }) {
  const { gatewayId } = useGatewayContext();
  const meta = DENY_LISTS[listKey];
  const entries = denyListEntries(config, listKey);
  const addId = useId();
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(null);
  const [editing, setEditing] = useState(null);
  const [editError, setEditError] = useState(null);
  const [removing, setRemoving] = useState(null);
  const ref = useRef(null);

  useEffect(() => {
    if (focused && typeof ref.current?.scrollIntoView === "function") {
      ref.current.scrollIntoView({ block: "center" });
    }
  }, [focused]);

  const commit = (next, onDone) =>
    save.mutate(
      {
        gatewayId,
        patch: denyListPatch(config, listKey, next),
        saved: config,
      },
      { onSuccess: onDone },
    );

  const add = () => {
    const { value, error: problem } = validateDenyEntry(
      draft,
      entries,
      listKey,
    );
    setError(problem);
    if (problem) return;
    commit([...entries, value], () => setDraft(""));
  };

  const saveEdit = () => {
    const { value, error: problem } = validateDenyEntry(
      editing.text,
      entries,
      listKey,
      editing.index,
    );
    setEditError(problem);
    if (problem) return;
    commit(
      entries.map((entry, i) => (i === editing.index ? value : entry)),
      () => setEditing(null),
    );
  };

  const remove = () => {
    const entry = removing;
    setRemoving(null);
    commit(
      entries.filter((e) => e !== entry),
      () => {},
    );
  };

  return (
    <Box
      ref={ref}
      data-testid={`deny-list-${listKey}`}
      data-highlighted={focused ? "true" : undefined}
      sx={
        focused
          ? { outline: 2, outlineColor: "primary.main", borderRadius: 2 }
          : undefined
      }
    >
      <SettingsPanel
        title={meta.title}
        description={DESCRIPTIONS[listKey]}
        actions={
          focused ? (
            <Chip
              size="small"
              color="primary"
              label="Named in the refusal"
              variant="outlined"
            />
          ) : null
        }
      >
        {listKey === "tool_policy.deny" && (
          <ToolPolicyState toolPolicy={config?.tool_policy} />
        )}
        {entries.length === 0 ? (
          <Typography typography="s2" color="text.secondary">
            {meta.empty}
          </Typography>
        ) : (
          <Stack direction="row" gap={1} flexWrap="wrap">
            {entries.map((entry, index) =>
              editing?.index === index ? (
                <Stack
                  key={entry}
                  direction="row"
                  gap={1}
                  alignItems="flex-start"
                >
                  <TextField
                    size="small"
                    autoFocus
                    label={`Edit ${meta.noun}`}
                    value={editing.text}
                    onChange={(event) => {
                      setEditError(null);
                      setEditing({ index, text: event.target.value });
                    }}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        saveEdit();
                      }
                    }}
                    error={Boolean(editError)}
                    helperText={editError || " "}
                  />
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    onClick={saveEdit}
                    disabled={save.isPending}
                  >
                    Save
                  </Button>
                  <Button
                    size="small"
                    onClick={() => {
                      setEditing(null);
                      setEditError(null);
                    }}
                  >
                    Cancel
                  </Button>
                </Stack>
              ) : (
                <Stack key={entry} direction="row" alignItems="center">
                  <Chip
                    size="small"
                    variant="outlined"
                    color="error"
                    label={entry}
                    data-testid={`deny-chip-${listKey}-${entry}`}
                    data-highlighted={
                      focused && focusItem === entry ? "true" : undefined
                    }
                    aria-current={
                      focused && focusItem === entry ? "true" : undefined
                    }
                    sx={
                      focused && focusItem === entry
                        ? { outline: 2, outlineColor: "primary.main" }
                        : undefined
                    }
                  />
                  {canEdit && (
                    <>
                      <IconButton
                        size="small"
                        aria-label={`Edit ${entry}`}
                        disabled={save.isPending}
                        onClick={() => {
                          setEditError(null);
                          setEditing({ index, text: entry });
                        }}
                      >
                        <Icon icon="solar:pen-linear" width={16} />
                      </IconButton>
                      <IconButton
                        size="small"
                        aria-label={`Remove ${entry}`}
                        disabled={save.isPending}
                        sx={{ color: "status.danger.fg" }}
                        onClick={() => setRemoving(entry)}
                      >
                        <Icon icon="solar:trash-bin-trash-linear" width={16} />
                      </IconButton>
                    </>
                  )}
                </Stack>
              ),
            )}
          </Stack>
        )}
        {canEdit ? (
          // The label sits on its own line, so the field and Add share one
          // row and line up top and bottom.
          <Box>
            <Typography
              component="label"
              htmlFor={addId}
              typography="s1"
              fontWeight="fontWeightMedium"
              color="text.primary"
              sx={{ display: "block", mb: 0.75 }}
            >
              {`Add a ${meta.entryLabel}`}
            </Typography>
            <Stack direction="row" gap={1} alignItems="flex-start">
              <TextField
                id={addId}
                size="small"
                value={draft}
                onChange={(event) => {
                  setError(null);
                  setDraft(event.target.value);
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    add();
                  }
                }}
                error={Boolean(error)}
                helperText={error || " "}
                sx={{ width: 280 }}
              />
              <Button
                variant="outlined"
                onClick={add}
                disabled={save.isPending}
                sx={{ height: 32, flexShrink: 0 }}
              >
                Add
              </Button>
            </Stack>
          </Box>
        ) : (
          <Typography typography="s2" color="text.secondary">
            {gatewayAdminWhere(meta.adminAction, DENY_RULES_PLACE)}
          </Typography>
        )}
        <ConfirmDialog
          open={removing !== null}
          title={`Remove ${removing ?? "entry"}?`}
          message="The list is saved right away."
          confirmLabel="Remove"
          onClose={() => setRemoving(null)}
          onConfirm={remove}
        />
      </SettingsPanel>
    </Box>
  );
}

DenyListPanel.propTypes = {
  listKey: PropTypes.string.isRequired,
  config: PropTypes.object,
  focused: PropTypes.bool,
  focusItem: PropTypes.string,
  canEdit: PropTypes.bool,
  save: PropTypes.object.isRequired,
};

// The tool, model and vendor deny lists of the org config, each saved on its
// own through the org-config update (a merge patch of that section's list), so
// every other field of the section stays as stored. `focusList` and
// `focusItem` come from a refusal's deep link and mark the list, and the
// entry, the refusal named.
export default function DenyListPanels({ focusList, focusItem }) {
  const { canEdit } = useGatewayAdmin();
  const { data: config, isLoading, error } = useOrgConfig();
  const save = useConfigPatch({
    action: "Saving the deny list",
    successMessage: "Deny list saved",
  });

  if (isLoading) {
    return (
      <Skeleton
        variant="rounded"
        height={240}
        data-testid="deny-lists-loading"
      />
    );
  }
  if (error) {
    return (
      <Alert severity="error">
        Couldn&apos;t read the deny lists. Try again in a moment.
      </Alert>
    );
  }

  return (
    <Stack gap={3} data-testid="deny-list-panels">
      {DENY_LIST_KEYS.map((listKey) => (
        <DenyListPanel
          key={listKey}
          listKey={listKey}
          config={config}
          focused={focusList === listKey}
          focusItem={focusItem}
          canEdit={canEdit}
          save={save}
        />
      ))}
    </Stack>
  );
}

DenyListPanels.propTypes = {
  focusList: PropTypes.string,
  focusItem: PropTypes.string,
};
