import PropTypes from "prop-types";
import { Icon } from "@iconify/react";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { InfoHint } from "../../components/frame";
import AdmissionBindingsEditor from "./AdmissionBindingsEditor";
import AdmissionKeyReference from "./AdmissionKeyReference";
import { draftKeyLabeler } from "./keyLabels";
import {
  AMOUNT_CONTRACT,
  effectiveMicros,
  formatMicros,
  parseUsd,
} from "./admissionPolicy";

// What the gateway will actually enforce for the amount typed, or why it is
// refused. The same parse the save uses, so the caption cannot disagree.
function AmountCaption({ text, testId }) {
  let content;
  let error = false;
  if (String(text).trim() === "") {
    content = "Enter a limit. $0 blocks all requests under this cap.";
  } else {
    try {
      const micros = effectiveMicros(parseUsd(text).value);
      content = `Enforced as ${formatMicros(micros)}.`;
    } catch (failure) {
      content = failure.message;
      error = true;
    }
  }
  return (
    <Typography
      variant="caption"
      color={error ? "error" : "text.secondary"}
      data-testid={testId}
    >
      {content}
    </Typography>
  );
}
AmountCaption.propTypes = {
  text: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
};

export default function AdmissionPolicyForm({
  draft,
  onChange,
  busy,
  revision,
  validation,
  canActivate,
  activationNotice,
  report,
  keys,
  keyNames,
  policyKeyIds,
  onReloadKeys,
  onActivate,
  onCancel,
  discardDisabled,
  navigationNotice,
}) {
  const nameOf = draftKeyLabeler(keyNames, policyKeyIds, draft, report);
  const updateRow = (kind, index, field, value) =>
    onChange({
      ...draft,
      [kind]: draft[kind].map((row, i) =>
        i === index ? { ...row, [field]: value } : row,
      ),
    });
  return (
    <Stack spacing={2} data-testid="admission-draft">
      <Typography variant="subtitle2">
        Local draft
        {revision > 0 && ` · based on revision ${revision}`}
      </Typography>
      {navigationNotice}
      <Alert severity="info">
        Activate draft turns on budgets and applies these caps immediately;
        other changes in this editor aren&apos;t saved.
      </Alert>
      <Box
        component="fieldset"
        disabled={busy}
        sx={{ border: 0, p: 0, m: 0, minWidth: 0 }}
      >
        <Stack spacing={2}>
          <Typography
            variant="body2"
            color="text.secondary"
            data-testid="admission-amount-contract"
          >
            {AMOUNT_CONTRACT}
          </Typography>
          {[
            ["agents", "Agent", "agent"],
            ["key_ids", "Key", "key"],
          ].map(([kind, label, action]) => (
            <Stack spacing={1} key={kind}>
              <Typography variant="subtitle2">
                {label} caps · Daily (UTC) · Hard block
              </Typography>
              {draft[kind].map((row, index) => (
                <Stack key={index} spacing={0.5}>
                  <Box
                    sx={{
                      display: "grid",
                      gridTemplateColumns: {
                        xs: "minmax(0, 1fr) auto",
                        sm: "minmax(0, 1fr) minmax(0, 1fr) auto",
                      },
                      alignItems: "center",
                      gap: 1,
                    }}
                  >
                    <Box sx={{ gridColumn: { xs: "1 / -1", sm: "auto" } }}>
                      {kind === "key_ids" && row.id && !row.manual ? (
                        <AdmissionKeyReference
                          label={`${label} ${index + 1}`}
                          name={nameOf(row.id)}
                          value={row.id}
                          onEdit={() => updateRow(kind, index, "manual", true)}
                        />
                      ) : (
                        <TextField
                          size="small"
                          fullWidth
                          autoFocus={row.manual}
                          label={`${label} ${index + 1} identity`}
                          value={row.id}
                          onChange={(event) =>
                            updateRow(kind, index, "id", event.target.value)
                          }
                        />
                      )}
                    </Box>
                    <TextField
                      size="small"
                      fullWidth
                      label={`${label} ${index + 1} limit (USD)`}
                      type="number"
                      value={row.limit}
                      inputProps={{ min: 0, max: 1_000_000_000, step: "any" }}
                      onChange={(event) =>
                        updateRow(kind, index, "limit", event.target.value)
                      }
                    />
                    <IconButton
                      size="small"
                      aria-label={`Remove ${label.toLowerCase()} ${index + 1} from draft`}
                      sx={{
                        alignSelf: "end",
                        minInlineSize: { xs: 44, sm: 0 },
                        minBlockSize: { xs: 44, sm: 0 },
                      }}
                      onClick={() =>
                        onChange({
                          ...draft,
                          [kind]: draft[kind].filter((_, i) => i !== index),
                        })
                      }
                    >
                      <Icon icon="solar:trash-bin-trash-linear" width={14} />
                    </IconButton>
                  </Box>
                  <AmountCaption
                    text={row.limit}
                    testId={`admission-effective-${kind}-${index}`}
                  />
                </Stack>
              ))}
              <Button
                size="small"
                variant="outlined"
                sx={{ alignSelf: "flex-start" }}
                onClick={() =>
                  onChange({
                    ...draft,
                    [kind]: [
                      ...draft[kind],
                      { id: "", limit: "", manual: kind === "key_ids" },
                    ],
                  })
                }
              >
                Add {action} cap
              </Button>
            </Stack>
          ))}
          <AdmissionBindingsEditor
            draft={draft}
            onChange={onChange}
            busy={busy}
            report={report}
            keys={keys}
            keyNameOf={nameOf}
            onReloadKeys={onReloadKeys}
          />
          <Stack spacing={0.5}>
            <TextField
              size="small"
              label="Per-run ceiling (USD)"
              type="number"
              value={draft.runLimit}
              inputProps={{ min: 0, max: 1_000_000_000, step: "any" }}
              onChange={(event) =>
                onChange({ ...draft, runLimit: event.target.value })
              }
              helperText="Leave blank for no ceiling on new runs. $0 blocks all requests under this ceiling."
            />
            {draft.runLimit !== "" && (
              <AmountCaption
                text={draft.runLimit}
                testId="admission-effective-run"
              />
            )}
          </Stack>
          <Typography variant="body2" color="text.secondary">
            Check your existing budgets first: the gateway blocks requests it
            can&apos;t price or check against a cap.
            <InfoHint
              label="About blocked requests"
              title="If a request has no output limit, the gateway sets one."
            />
          </Typography>
        </Stack>
      </Box>
      {validation && (
        <Alert severity="warning" data-testid="admission-validation">
          {validation}
        </Alert>
      )}
      {activationNotice}
      <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
        <Button
          data-testid="admission-activate"
          variant="contained"
          color="primary"
          onClick={onActivate}
          disabled={busy || !canActivate}
        >
          Activate draft
        </Button>
        <Button
          variant="outlined"
          onClick={onCancel}
          disabled={discardDisabled}
        >
          Discard admission draft
        </Button>
      </Stack>
    </Stack>
  );
}
AdmissionPolicyForm.propTypes = {
  draft: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  revision: PropTypes.number.isRequired,
  validation: PropTypes.string,
  canActivate: PropTypes.bool,
  // Why Activate is disabled, shown beside it (e.g. no spend ledger).
  activationNotice: PropTypes.node,
  report: PropTypes.object.isRequired,
  keys: PropTypes.object.isRequired,
  keyNames: PropTypes.object.isRequired,
  policyKeyIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  onReloadKeys: PropTypes.func.isRequired,
  onActivate: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
  discardDisabled: PropTypes.bool,
  navigationNotice: PropTypes.node,
};
