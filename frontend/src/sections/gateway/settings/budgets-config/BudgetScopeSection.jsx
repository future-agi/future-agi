import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  Collapse,
  MenuItem,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { useConfirmRemoval } from "../../hooks/useConfirmRemoval";
import { useAvailableModels } from "../../hooks/useAvailableModels";
import {
  entryAction,
  modelLimitsIdle,
  tagBudgetWaits,
  waitingTagWords,
} from "../../budgets/budgetLevels";
import { matchBudgetKeyEntry } from "./matchBudgetKeyEntry";
import {
  AddEntryRow,
  ColumnHeader,
  GridScroller,
  LimitField,
  NameCell,
  RemoveButton,
} from "./BudgetGrid";
import { BUDGET_COLUMNS, PERIODS, gridSx } from "./constants";
import ModelAddRow from "./ModelAddRow";
import { budgetField } from "../typedEntries";

const COLUMN_LABELS = ["Name", "Limit (USD)", "Period", "Hard limit", ""];

// ---------------------------------------------------------------------------
// Per-model limits: an indented sub-list on the entry's own columns
// ---------------------------------------------------------------------------
const PerModelLimits = ({ perModel, onUpdate, newModelName, onType }) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const entries = perModel || {};
  // The model field stays hidden behind "Add model limit" until it is needed,
  // so a long list of entries reads as names and limits, not as empty fields.
  const [adding, setAdding] = useState(Boolean(newModelName));
  const hasEntries = Object.keys(entries).length > 0;

  const handleAdd = () => {
    const model = newModelName.trim();
    if (!model) return;
    // The limit of a model that is listed already stays.
    if (!Object.prototype.hasOwnProperty.call(entries, model))
      onUpdate({ ...entries, [model]: 0 });
    onType("");
    setAdding(false);
  };

  const handleChange = (model, value) => {
    onUpdate({ ...entries, [model]: Number(value) || 0 });
  };

  const handleRemove = (model) => {
    requestRemoval(`Per-model budget ${model}`, () => {
      const updated = { ...entries };
      delete updated[model];
      onUpdate(updated);
    });
  };

  return (
    <Box sx={{ mt: 0.5 }}>
      {confirmation}
      {hasEntries && (
        <Typography
          component="p"
          typography="s1"
          fontWeight={500}
          color="text.secondary"
          sx={{ pl: 2, mb: 0.5 }}
        >
          Per-model limits
        </Typography>
      )}
      {Object.entries(entries).map(([model, limit]) => (
        <Box key={model} sx={{ ...gridSx(BUDGET_COLUMNS), py: 0.5 }}>
          <NameCell name={model} indent mono />
          <LimitField
            value={limit || ""}
            placeholder="USD"
            label={`Limit for ${model} (USD)`}
            onChange={(e) => handleChange(model, e.target.value)}
          />
          <Box />
          <Box />
          <RemoveButton
            label={`Remove model limit ${model}`}
            onClick={() => handleRemove(model)}
          />
        </Box>
      ))}
      {adding ? (
        <ModelAddRow
          options={availableModels}
          value={newModelName}
          onChange={onType}
          onAdd={handleAdd}
          sx={{ pl: 2, mt: 0.5 }}
        />
      ) : (
        <Button
          size="small"
          startIcon={<Icon icon="solar:add-linear" width={16} />}
          onClick={() => setAdding(true)}
          sx={{ ml: 1, color: "text.link" }}
        >
          Add model limit
        </Button>
      )}
    </Box>
  );
};

PerModelLimits.propTypes = {
  perModel: PropTypes.object,
  onUpdate: PropTypes.func.isRequired,
  newModelName: PropTypes.string.isRequired,
  onType: PropTypes.func.isRequired,
};

const KeyMatch = ({
  name,
  apiKeys,
  apiKeysLoading = false,
  apiKeysError = false,
  budgetKeyMatches = undefined,
  budgetKeyMatchesLoading = false,
  budgetKeyMatchesError = false,
}) => {
  const hasServerMatch =
    budgetKeyMatches != null &&
    Object.prototype.hasOwnProperty.call(budgetKeyMatches, name);
  if (hasServerMatch) {
    const serverMatch = budgetKeyMatches[name];
    if (serverMatch?.matched) {
      const label =
        serverMatch.key_name ||
        serverMatch.gateway_key_id ||
        serverMatch.key_id ||
        name;
      return (
        <Typography
          typography="s3"
          color="success.main"
          noWrap
          data-testid={`budget-key-match-${name}`}
        >
          Matches key {label}
        </Typography>
      );
    }
    return (
      <Typography
        typography="s3"
        color="warning.main"
        data-testid={`budget-key-nomatch-${name}`}
      >
        No key matches, so it is not in force
      </Typography>
    );
  }
  const matched = matchBudgetKeyEntry(name, apiKeys);
  if (matched) {
    return (
      <Typography
        typography="s3"
        color="success.main"
        noWrap
        data-testid={`budget-key-match-${name}`}
      >
        Matches key {matched.name || matched.keyPrefix || matched.id}
      </Typography>
    );
  }
  if (
    budgetKeyMatchesLoading ||
    budgetKeyMatchesError ||
    apiKeysLoading ||
    apiKeysError
  ) {
    return null;
  }
  return (
    <Typography
      typography="s3"
      color="warning.main"
      data-testid={`budget-key-nomatch-${name}`}
    >
      No key matches, so it is not in force
    </Typography>
  );
};

KeyMatch.propTypes = {
  name: PropTypes.string.isRequired,
  apiKeys: PropTypes.array,
  apiKeysLoading: PropTypes.bool,
  apiKeysError: PropTypes.bool,
  budgetKeyMatches: PropTypes.object,
  budgetKeyMatchesLoading: PropTypes.bool,
  budgetKeyMatchesError: PropTypes.bool,
};

// Beside a tag budget from before the gateway counted every request with its
// tag: what it does, and the way to let it hold them. A save that changes the
// budget lets it as well: the server decides that by comparing.
const WaitingTag = ({ name, entry, onStart }) => {
  const { holdsNow, hold, held } = waitingTagWords(name, entryAction(entry));
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ mt: 0.5 }}
    >
      <Typography typography="s3" color="text.secondary">
        {`${holdsNow}, and not ${held} until it is changed and saved.`}
      </Typography>
      <Button
        size="small"
        variant="outlined"
        onClick={onStart}
        aria-label={`Let ${name} ${hold} all`}
      >
        {`Let it ${hold} all`}
      </Button>
    </Stack>
  );
};

WaitingTag.propTypes = {
  name: PropTypes.string.isRequired,
  entry: PropTypes.object.isRequired,
  onStart: PropTypes.func.isRequired,
};

// The model limits of a budget without a limit of its own apply only where the
// budget says so (per_model_alone). A tag budget says it with request_tags, which
// the server adds when the budget is saved.
const appliesModelLimitsByField = (levelKey, entry) =>
  levelKey !== "tags" && !(Number(entry.limit) > 0);

const WaitingModelLimits = ({ name, onStart }) => (
  <Stack
    direction="row"
    alignItems="center"
    flexWrap="wrap"
    gap={1}
    sx={{ mt: 0.5, pl: 2 }}
  >
    <Typography typography="s3" color="text.secondary">
      These model limits do not apply yet, because this budget has no limit of
      its own. They apply once one of them is changed and saved.
    </Typography>
    <Button
      size="small"
      variant="outlined"
      onClick={onStart}
      aria-label={`Let the model limits of ${name} apply`}
    >
      Let them apply
    </Button>
  </Stack>
);

WaitingModelLimits.propTypes = {
  name: PropTypes.string.isRequired,
  onStart: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// One scope (teams, users, keys, tags): heading + note + count, disclosure,
// aligned rows, one add row
// ---------------------------------------------------------------------------
const BudgetScopeSection = ({
  title,
  note,
  levelKey,
  entries,
  saved,
  onUpdate,
  addLabel,
  placeholder,
  apiKeys,
  apiKeysLoading = false,
  apiKeysError = false,
  budgetKeyMatches = undefined,
  budgetKeyMatchesLoading = false,
  budgetKeyMatchesError = false,
  waiting,
  typed,
  onType,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const field = budgetField(levelKey);
  const newName = typed[field] ?? "";
  const [expanded, setExpanded] = useState(
    Boolean(newName) ||
      Object.keys(entries || {}).some(
        (name) => typed[budgetField(levelKey, name)],
      ),
  );
  const bodyId = useId();
  const noteId = useId();
  const [duplicateError, setDuplicateError] = useState("");
  const items = entries || {};
  const count = Object.keys(items).length;
  const entryLabel = title.toLowerCase().replace(/budgets$/, "budget");

  const handleAdd = () => {
    const name = newName.trim();
    if (!name) return;
    if (Object.prototype.hasOwnProperty.call(items, name)) {
      setDuplicateError(`This ${entryLabel} already exists.`);
      return;
    }
    const updated = { ...items, [name]: { limit: 0 } };
    onUpdate(updated);
    onType({ [field]: "" });
    setDuplicateError("");
    setExpanded(true);
  };

  const handleRemove = (name) => {
    requestRemoval(`${title}: ${name}`, () => {
      const updated = { ...items };
      delete updated[name];
      if (newName.trim() === name) setDuplicateError("");
      onUpdate(updated);
      onType({ [budgetField(levelKey, name)]: "" });
    });
  };

  const handleEntryChange = (name, field, value) => {
    const updated = { ...items };
    updated[name] = { ...(updated[name] || {}), [field]: value };
    onUpdate(updated);
  };

  // A model limit that is typed here applies, also without a limit above it. When
  // the last one is put back as it was saved, whether they apply is, too.
  const handleModelLimits = (name, perModel) => {
    const entry = items[name] || {};
    const savedEntry = saved?.[name] || {};
    const savedLimits = savedEntry.per_model || savedEntry.perModel || {};
    const hasTyped = (limits) =>
      Object.entries(limits || {}).some(
        ([model, limit]) =>
          Number(limit) > 0 && Number(limit) !== Number(savedLimits[model]),
      );
    const updated = { ...entry, per_model: perModel };
    if (hasTyped(perModel)) {
      if (appliesModelLimitsByField(levelKey, entry))
        updated.per_model_alone = true;
    } else if (hasTyped(entry.per_model || entry.perModel)) {
      if (savedEntry.per_model_alone === undefined)
        delete updated.per_model_alone;
      else updated.per_model_alone = savedEntry.per_model_alone;
    }
    onUpdate({ ...items, [name]: updated });
  };

  return (
    <Box sx={{ py: 1.5 }}>
      {confirmation}
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography component="h4" sx={{ m: 0 }}>
          <ButtonBase
            aria-expanded={expanded}
            aria-controls={bodyId}
            aria-describedby={noteId}
            onClick={() => setExpanded(!expanded)}
            sx={{
              gap: 0.75,
              px: 0.5,
              mx: -0.5,
              py: 0.25,
              borderRadius: 0.5,
              "&:hover": { bgcolor: "action.hover" },
              "&.Mui-focusVisible": {
                outline: "2px solid",
                outlineColor: "primary.main",
              },
            }}
          >
            <Icon
              icon={
                expanded
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={14}
            />
            <Typography
              component="span"
              typography="s1"
              fontWeight={500}
              color="text.primary"
            >
              {title}
            </Typography>
          </ButtonBase>
        </Typography>
        {count > 0 && (
          <Chip
            label={count}
            size="small"
            variant="outlined"
            aria-label={`${count} ${count === 1 ? "entry" : "entries"}`}
          />
        )}
      </Stack>
      <Typography
        id={noteId}
        component="p"
        typography="s3"
        color="text.secondary"
        sx={{ pl: 2.75 }}
      >
        {note}
      </Typography>

      <Collapse in={expanded} id={bodyId}>
        <Box sx={{ pt: 1.5, pl: 2.75 }}>
          {count === 0 ? (
            <Typography
              component="p"
              typography="s1"
              color="text.secondary"
              sx={{ mb: 1 }}
            >
              No {title.toLowerCase()} yet.
            </Typography>
          ) : (
            <GridScroller>
              <ColumnHeader columns={BUDGET_COLUMNS} labels={COLUMN_LABELS} />
              {Object.entries(items).map(([name, cfg]) => {
                const config = cfg || {};
                const hardValue =
                  config.hard !== undefined ? config.hard : true;
                const tagWaits = tagBudgetWaits(name, config, waiting);
                const limitsWait =
                  (levelKey !== "tags" || tagWaits) && modelLimitsIdle(config);
                return (
                  <Box
                    key={name}
                    sx={{
                      py: 1,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Box sx={gridSx(BUDGET_COLUMNS)}>
                      <NameCell name={name}>
                        {levelKey === "keys" &&
                          (Array.isArray(apiKeys) ||
                            budgetKeyMatches != null ||
                            budgetKeyMatchesLoading ||
                            budgetKeyMatchesError) && (
                            <KeyMatch
                              name={name}
                              apiKeys={apiKeys}
                              apiKeysLoading={apiKeysLoading}
                              apiKeysError={apiKeysError}
                              budgetKeyMatches={budgetKeyMatches}
                              budgetKeyMatchesLoading={budgetKeyMatchesLoading}
                              budgetKeyMatchesError={budgetKeyMatchesError}
                            />
                          )}
                      </NameCell>
                      <LimitField
                        value={config.limit || ""}
                        onChange={(e) =>
                          handleEntryChange(
                            name,
                            "limit",
                            Number(e.target.value) || 0,
                          )
                        }
                      />
                      <TextField
                        select
                        size="small"
                        fullWidth
                        value={config.period || ""}
                        onChange={(e) =>
                          handleEntryChange(name, "period", e.target.value)
                        }
                        SelectProps={{ displayEmpty: true }}
                        inputProps={{ "aria-label": "Period" }}
                      >
                        <MenuItem value="">Default</MenuItem>
                        {PERIODS.map((p) => (
                          <MenuItem key={p.value} value={p.value}>
                            {p.label}
                          </MenuItem>
                        ))}
                      </TextField>
                      <Box>
                        <Switch
                          size="small"
                          checked={hardValue}
                          onChange={(e) =>
                            handleEntryChange(name, "hard", e.target.checked)
                          }
                          inputProps={{ "aria-label": `Hard limit ${name}` }}
                        />
                      </Box>
                      <RemoveButton
                        label={`Remove ${entryLabel} ${name}`}
                        onClick={() => handleRemove(name)}
                      />
                    </Box>
                    {tagWaits && !limitsWait && (
                      <WaitingTag
                        name={name}
                        entry={config}
                        onStart={() =>
                          handleEntryChange(name, "request_tags", true)
                        }
                      />
                    )}
                    <PerModelLimits
                      perModel={config.per_model || config.perModel}
                      onUpdate={(pm) => handleModelLimits(name, pm)}
                      newModelName={typed[budgetField(levelKey, name)] ?? ""}
                      onType={(model) =>
                        onType({ [budgetField(levelKey, name)]: model })
                      }
                    />
                    {limitsWait && (
                      <WaitingModelLimits
                        name={name}
                        onStart={() =>
                          handleEntryChange(
                            name,
                            levelKey === "tags"
                              ? "request_tags"
                              : "per_model_alone",
                            true,
                          )
                        }
                      />
                    )}
                  </Box>
                );
              })}
            </GridScroller>
          )}

          <AddEntryRow
            label={addLabel}
            placeholder={placeholder}
            value={newName}
            onChange={(val) => {
              onType({ [field]: val });
              if (duplicateError) setDuplicateError("");
            }}
            onAdd={handleAdd}
            error={duplicateError}
            sx={{ mt: 1.5 }}
          />
        </Box>
      </Collapse>
    </Box>
  );
};

BudgetScopeSection.propTypes = {
  title: PropTypes.string.isRequired,
  note: PropTypes.string.isRequired,
  levelKey: PropTypes.string.isRequired,
  entries: PropTypes.object,
  // The entries as they are saved.
  saved: PropTypes.object,
  onUpdate: PropTypes.func.isRequired,
  addLabel: PropTypes.string.isRequired,
  placeholder: PropTypes.string,
  apiKeys: PropTypes.array,
  apiKeysLoading: PropTypes.bool,
  apiKeysError: PropTypes.bool,
  budgetKeyMatches: PropTypes.object,
  budgetKeyMatchesLoading: PropTypes.bool,
  budgetKeyMatchesError: PropTypes.bool,
  // The tag budgets that wait for a save (tagBudgetWaits).
  waiting: PropTypes.arrayOf(PropTypes.string),
  typed: PropTypes.object.isRequired,
  onType: PropTypes.func.isRequired,
};

export default BudgetScopeSection;
