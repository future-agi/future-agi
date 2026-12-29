import React, { useEffect, useRef, useState } from "react";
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
import { InfoHint } from "../components/frame";
import { atFieldSx } from "../components/frame/fieldRow";
import { gatewayAdminWhere } from "../constants/gatewayAdmin";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { isConfigConflict, useConfigPatch } from "../hooks/useConfigPatch";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { NamedInRefusalChip, REFUSAL_HIGHLIGHT_SX } from "./RefusalHighlight";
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
  "managed_models.deny_models": (
    <>
      Future AGI managed models the gateway refuses
      (managed_models.deny_models).
      <InfoHint
        label="About model patterns"
        title="An entry is a pattern: * matches any run of characters. Deny wins over allow, and denying a base model also denies its variants."
      />
    </>
  ),
  "managed_models.deny_vendors": (
    <>
      Vendors whose Future AGI managed models the gateway refuses
      (managed_models.deny_vendors).
      <InfoHint
        label="About vendor patterns"
        title="An entry is a pattern: * matches any run of characters. Deny wins over allow."
      />
    </>
  ),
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
      typography="s1"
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

function DenyListPanel({
  listKey,
  config,
  focused,
  focusItem,
  canEdit,
  save,
  editing,
  setEditing,
  locked,
}) {
  const { gatewayId } = useGatewayContext();
  const meta = DENY_LISTS[listKey];
  const [draft, setDraft] = useState("");
  const [error, setError] = useState(null);
  const [editError, setEditError] = useState(null);
  const [removing, setRemoving] = useState(null);
  const entries = denyListEntries(editing?.config ?? config, listKey);
  const busy = save.isPending || locked;
  const ref = useRef(null);

  useEffect(() => {
    if (focused && typeof ref.current?.scrollIntoView === "function") {
      ref.current.scrollIntoView({ block: "center" });
    }
  }, [focused]);

  const commit = (from, next, callbacks) =>
    save.mutate(
      { gatewayId, patch: denyListPatch(from, listKey, next), saved: from },
      callbacks,
    );

  const add = () => {
    if (busy) return;
    const { value, error: problem } = validateDenyEntry(
      draft,
      denyListEntries(config, listKey),
      listKey,
    );
    setError(problem);
    if (problem) return;
    commit(config, [...denyListEntries(config, listKey), value], {
      onSuccess: () => setDraft(""),
    });
  };

  const saveEdit = () => {
    if (save.isPending) return;
    const { value, error: problem } = validateDenyEntry(
      editing.text,
      entries,
      listKey,
      editing.index,
    );
    setEditError(problem);
    if (problem) return;
    commit(
      editing.config,
      entries.map((entry, i) => (i === editing.index ? value : entry)),
      {
        onSuccess: () => setEditing(null),
        onError: (err) => isConfigConflict(err) && setEditing(null),
      },
    );
  };

  const remove = () => {
    const { entry, config: from } = removing;
    setRemoving(null);
    commit(
      from,
      denyListEntries(from, listKey).filter((e) => e !== entry),
    );
  };

  return (
    <Box
      ref={ref}
      data-testid={`deny-list-${listKey}`}
      data-highlighted={focused ? "true" : undefined}
      sx={focused ? REFUSAL_HIGHLIGHT_SX : undefined}
    >
      <SettingsPanel
        title={meta.title}
        description={DESCRIPTIONS[listKey]}
        actions={focused ? <NamedInRefusalChip /> : null}
      >
        {listKey === "tool_policy.deny" && (
          <ToolPolicyState toolPolicy={config?.tool_policy} />
        )}
        {entries.length === 0 ? (
          <Typography typography="s1" color="text.secondary">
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
                      setEditing({ ...editing, text: event.target.value });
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
                  <Box sx={{ ...atFieldSx, gap: 1 }}>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={saveEdit}
                      disabled={save.isPending}
                    >
                      Save
                    </Button>
                    <Button
                      size="small"
                      color="inherit"
                      onClick={() => {
                        setEditing(null);
                        setEditError(null);
                      }}
                    >
                      Cancel
                    </Button>
                  </Box>
                </Stack>
              ) : (
                <Stack key={entry} direction="row" alignItems="center">
                  <Chip
                    size="small"
                    variant="outlined"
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
                        ? REFUSAL_HIGHLIGHT_SX
                        : undefined
                    }
                  />
                  {canEdit && (
                    <>
                      <IconButton
                        size="small"
                        aria-label={`Edit ${entry}`}
                        disabled={busy}
                        onClick={() => {
                          setEditError(null);
                          setEditing({ index, text: entry, config });
                        }}
                      >
                        <Icon icon="solar:pen-linear" width={14} />
                      </IconButton>
                      <IconButton
                        size="small"
                        aria-label={`Remove ${entry}`}
                        disabled={busy}
                        onClick={() => setRemoving({ entry, config })}
                      >
                        <Icon icon="solar:trash-bin-trash-linear" width={14} />
                      </IconButton>
                    </>
                  )}
                </Stack>
              ),
            )}
          </Stack>
        )}
        {canEdit ? (
          <Stack direction="row" gap={1} alignItems="flex-start">
            <TextField
              size="small"
              label={`Add a ${meta.entryLabel}`}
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
              helperText={
                error || (locked ? "Save or cancel the open edit first." : " ")
              }
              sx={{ width: 280 }}
            />
            <Box sx={atFieldSx}>
              <Button variant="outlined" onClick={add} disabled={busy}>
                Add
              </Button>
            </Box>
          </Stack>
        ) : (
          <Typography typography="s1" color="text.secondary">
            {gatewayAdminWhere(meta.adminAction, DENY_RULES_PLACE)}
          </Typography>
        )}
        <ConfirmDialog
          open={removing !== null}
          title={`Remove ${removing?.entry ?? "entry"}?`}
          message="The list is saved right away."
          confirmLabel="Remove"
          confirmColor="error"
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
  editing: PropTypes.object,
  setEditing: PropTypes.func.isRequired,
  locked: PropTypes.bool.isRequired,
};

// The tool, model and vendor deny lists of the org config, each saved on its
// own through the org-config update (a merge patch of that section's list), so
// every other field of the section stays as stored. `focusList` and
// `focusItem` come from a refusal's deep link and mark the list, and the
// entry, the refusal named.
export default function DenyListPanels({ focusList, focusItem }) {
  const { canEdit } = useGatewayAdmin();
  const { data: config, isLoading, error, refetch } = useOrgConfig();
  const save = useConfigPatch({
    action: "Saving the deny list",
    successMessage: "Deny list saved",
  });
  // The open edit of each config section. It keeps the config it was opened
  // from: a newer read can hold another entry at the same place in the list.
  // Until it is saved or cancelled, nothing else in its section can be changed,
  // because that would make the edit's own save a conflict.
  const [edits, setEdits] = useState({});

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
      <Alert
        severity="error"
        action={
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => refetch?.()}
          >
            Try again
          </Button>
        }
      >
        Couldn&apos;t read the deny lists.
      </Alert>
    );
  }

  return (
    <Stack gap={3} data-testid="deny-list-panels">
      {DENY_LIST_KEYS.map((listKey) => {
        const { section } = DENY_LISTS[listKey];
        const open = edits[section] ?? null;
        return (
          <DenyListPanel
            key={listKey}
            listKey={listKey}
            config={config}
            focused={focusList === listKey}
            focusItem={focusItem}
            canEdit={canEdit}
            save={save}
            editing={open?.listKey === listKey ? open : null}
            setEditing={(next) =>
              setEdits((current) => ({
                ...current,
                [section]: next && { ...next, listKey },
              }))
            }
            locked={open !== null}
          />
        );
      })}
    </Stack>
  );
}

DenyListPanels.propTypes = {
  focusList: PropTypes.string,
  focusItem: PropTypes.string,
};
