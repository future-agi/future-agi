import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { InfoHint } from "../../components/frame";
import EmptyState from "src/components/empty-state";
import EventTime from "../../components/EventTime";
import StackedRowCards from "../../components/StackedRowCards";
import useCardLayout from "../../components/useCardLayout";
import { GatewayIcon } from "../../shell/gateway-icons";
import CopyReference from "../CopyReference";
import {
  amountNote,
  amountView,
  policyRevision,
  readPolicy,
} from "./admissionPolicy";
import { CAPS_ON_MESSAGE, UNBOUND_KEY_MESSAGE } from "./capsWording";
import { hasKeyName, policyKeyLabeler, policyKeyReferences } from "./keyLabels";

// The threshold the gateway enforces, in dollars. It rounds the limit down
// to six decimals, so it can differ from the amount; the note then says so.
function EnforcedText({ value }) {
  const view = amountView(value);
  const note = amountNote(value);
  return (
    <>
      {view.micros === null ? "Invalid stored amount" : view.enforced}
      {note && (
        <Typography variant="caption" display="block" color="warning.main">
          {note}
        </Typography>
      )}
    </>
  );
}
EnforcedText.propTypes = { value: PropTypes.any };

function EnforcedCell({ value, testId }) {
  return (
    <TableCell data-testid={testId}>
      <EnforcedText value={value} />
    </TableCell>
  );
}
EnforcedCell.propTypes = {
  value: PropTypes.any,
  testId: PropTypes.string.isRequired,
};

// An agent name is shown as it is; an opaque key id goes behind Copy
// reference.
function Identity({ label, id, named = false }) {
  if (named) return label;
  return (
    <>
      {label} <CopyReference value={id} label={label} />
    </>
  );
}
Identity.propTypes = {
  label: PropTypes.string,
  id: PropTypes.string,
  named: PropTypes.bool,
};

export default function AdmissionPolicySummary({
  config,
  keyNames,
  canEdit = false,
  emptyAction = null,
  emptyActionDisabledReason = null,
}) {
  const view = readPolicy(config);
  const stacked = useCardLayout();
  const labelKey = policyKeyLabeler(keyNames, policyKeyReferences(view));
  const caps = [
    ...view.agentCaps.map((cap) => ({ ...cap, scope: "Agent", kind: "agent" })),
    ...view.keyCaps.map((cap) => ({ ...cap, scope: "Key", kind: "key" })),
  ].map((cap) => {
    const name = cap.kind === "agent" ? String(cap.id) : labelKey(cap.id);
    // A key with no known name reads "API key", which already says its
    // scope; a card title of "Key · API key" would say it twice.
    const unnamedKey = cap.kind === "key" && !hasKeyName(keyNames, cap.id);
    return {
      ...cap,
      name,
      title: unnamedKey ? name : `${cap.scope} · ${name}`,
    };
  });
  const cardRows = [
    ...caps.map((row) => ({ ...row, rowId: `${row.scope}:${row.id}` })),
    ...(view.runCeiling !== null
      ? [{ rowId: "run", scope: "Run ceiling", kind: "run" }]
      : []),
  ];
  const bindings = view.bindings.map(({ key, agent }) => ({
    key,
    agent,
    keyName: labelKey(key),
    agentName: String(agent),
  }));
  const capByAgent = new Map(view.agentCaps.map((cap) => [cap.id, cap]));
  const bindingsMissing =
    view.enabled && view.agentCaps.length > 0 && view.bindings.length === 0;
  const hasCaps = caps.length > 0 || view.runCeiling !== null;
  // A revision of 0 means no policy was ever saved; it tells nobody anything.
  const revision = policyRevision(config);
  return (
    <Stack spacing={1.5} data-testid="admission-policy-current">
      <Typography variant="subtitle2">
        <span>
          {view.enabled
            ? "Daily caps active in saved policy"
            : "Daily caps inactive"}
        </span>
        {revision > 0 && ` · Revision ${revision}`}
      </Typography>
      {hasCaps ? (
        stacked ? (
          <StackedRowCards
            aria-label="Current admission policy"
            rows={cardRows}
            getId={(row) => row.rowId}
            renderTitle={(row) =>
              row.kind === "run" ? (
                "Run ceiling · Organization base ceiling"
              ) : (
                <Identity
                  label={row.title}
                  id={row.id}
                  named={row.kind === "agent"}
                />
              )
            }
            renderMeta={(row) =>
              row.kind === "run"
                ? [
                    `Amount: ${amountView(view.runCeiling).configured}`,
                    <span key="e" data-testid="admission-enforced-run">
                      Enforced threshold:{" "}
                      <EnforcedText value={view.runCeiling} />
                    </span>,
                    "Per run, not daily",
                  ]
                : [
                    `Amount: ${amountView(row.limit).configured}`,
                    <span
                      key="e"
                      data-testid={`admission-enforced-${row.kind}-${row.id}`}
                    >
                      Enforced threshold: <EnforcedText value={row.limit} />
                    </span>,
                    `${row.period || "daily"} (UTC)`,
                    <span key="a">
                      First activated:{" "}
                      <EventTime value={row.activated_at} fallback="—" />
                    </span>,
                  ]
            }
          />
        ) : (
          <TableContainer>
            <Table size="small" aria-label="Current admission policy">
              <TableHead>
                <TableRow>
                  {[
                    "Scope",
                    "Identity",
                    "Amount (USD)",
                    "Enforced threshold",
                    "Period",
                    "First activated",
                  ].map((label) => (
                    <TableCell key={label}>{label}</TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {caps.map((row) => (
                  <TableRow key={`${row.scope}:${row.id}`}>
                    <TableCell>{row.scope}</TableCell>
                    <TableCell sx={{ overflowWrap: "anywhere" }}>
                      <Identity
                        label={row.name}
                        id={row.id}
                        named={row.kind === "agent"}
                      />
                    </TableCell>
                    <TableCell>{amountView(row.limit).configured}</TableCell>
                    <EnforcedCell
                      value={row.limit}
                      testId={`admission-enforced-${row.kind}-${row.id}`}
                    />
                    <TableCell>{row.period || "daily"} (UTC)</TableCell>
                    <TableCell>
                      <EventTime value={row.activated_at} fallback="—" />
                    </TableCell>
                  </TableRow>
                ))}
                {view.runCeiling !== null && (
                  <TableRow>
                    <TableCell>Run ceiling</TableCell>
                    <TableCell>Organization base ceiling</TableCell>
                    <TableCell>
                      {amountView(view.runCeiling).configured}
                    </TableCell>
                    <EnforcedCell
                      value={view.runCeiling}
                      testId="admission-enforced-run"
                    />
                    <TableCell>Per run, not daily</TableCell>
                    <TableCell>—</TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          </TableContainer>
        )
      ) : (
        // One line and the one action that adds caps, inside the tile.
        <Box data-testid="admission-empty">
          <EmptyState
            icon={<GatewayIcon name="inbox" size={20} />}
            title="No admission caps configured"
            description={
              canEdit
                ? "Set daily agent or key caps, or a per-run ceiling."
                : "An Owner or Admin can set daily agent or key caps, or a per-run ceiling."
            }
            action={emptyAction}
            actionDisabledReason={emptyActionDisabledReason}
            sx={{ py: { xs: 3, sm: 4 }, px: 2, height: "auto" }}
          />
        </Box>
      )}
      {view.enabled && view.agentCaps.length > 0 && (
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="admission-unbound-key-note"
        >
          {UNBOUND_KEY_MESSAGE}
        </Typography>
      )}
      {view.bindings.length > 0 && stacked && (
        <Box data-testid="admission-bindings-current">
          <StackedRowCards
            aria-label="Current key bindings"
            rows={bindings}
            getId={(row) => row.key}
            renderTitle={(row) => <Identity label={row.keyName} id={row.key} />}
            renderMeta={(row) => [
              `Bound to ${row.agentName}`,
              `Agent cap: ${
                capByAgent.has(row.agent)
                  ? amountView(capByAgent.get(row.agent).limit).configured
                  : "No agent cap"
              }`,
            ]}
          />
        </Box>
      )}
      {view.bindings.length > 0 && !stacked && (
        <TableContainer data-testid="admission-bindings-current">
          <Table size="small" aria-label="Current key bindings">
            <TableHead>
              <TableRow>
                {["Key", "Bound to agent", "Agent cap"].map((label) => (
                  <TableCell key={label}>{label}</TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {bindings.map(({ key, agent, keyName, agentName }) => (
                <TableRow key={key}>
                  <TableCell sx={{ overflowWrap: "anywhere" }}>
                    <Identity label={keyName} id={key} />
                  </TableCell>
                  <TableCell sx={{ overflowWrap: "anywhere" }}>
                    <Identity label={agentName} id={agent} named />
                  </TableCell>
                  <TableCell>
                    {capByAgent.has(agent)
                      ? amountView(capByAgent.get(agent).limit).configured
                      : "No agent cap"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {caps.length > 0 && (
        <Typography variant="body2" color="text.secondary">
          First-activation times are kept across edits; they are not the latest
          activation time.
        </Typography>
      )}
      {/* The config read returns only the author's user id, so the copy
          names a member; the id shows on hover and on keyboard focus. */}
      {config?.created_by && (
        <Typography variant="body2" color="text.secondary">
          Last config change: saved by{" "}
          <Tooltip title={`User ID ${String(config.created_by)}`}>
            <Box
              component="span"
              tabIndex={0}
              data-testid="admission-config-author"
              sx={{
                textDecoration: "underline dotted",
                cursor: "help",
                borderRadius: 0.5,
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                },
              }}
            >
              a member of this organization
            </Box>
          </Tooltip>
          . This is who saved the config, not necessarily who turned the caps
          on.
        </Typography>
      )}
      {caps.length > 0 && (
        <Typography variant="body2" color="text.secondary">
          Daily agent and key caps count synchronous model spend, including
          BYOK; once a cap is used up, its requests are refused until 00:00 UTC.
          <InfoHint
            label="About daily caps"
            title="Counting starts when caps were first turned on; earlier spend is not imported. Agent caps use the key-to-agent links saved on the server, not an agent name the caller sends. Key references are identifiers, never API key secrets."
          />
        </Typography>
      )}
      {view.runCeiling !== null && (
        <Typography variant="body2" color="text.secondary">
          Daily run cap: not enforced in this release. The per-run ceiling never
          resets: once a run reaches it, the run&apos;s further requests are
          refused.
          <InfoHint
            label="About the per-run ceiling"
            title="Existing runs keep their stored limit; lowering a ceiling can limit them further. Removing or raising a ceiling doesn't refund spend or release existing run limits. Other limits, including routing rollout ceilings, still apply."
          />
        </Typography>
      )}
      {/* One notice for the whole policy: the binding problem when there is
          one (an error), then what daily caps being on means. */}
      {(bindingsMissing || view.enabled) && (
        <Alert
          severity={bindingsMissing ? "error" : "info"}
          data-testid={
            bindingsMissing ? "admission-bindings-missing" : undefined
          }
        >
          {bindingsMissing && (
            <Box component="span" display="block" sx={{ mb: 1 }}>
              Agent caps are on, but no API key is linked to an agent, so the
              gateway refuses requests from every execution key.{" "}
              {canEdit
                ? "Edit the caps, link keys to agents and activate again."
                : "Ask an Owner or Admin to link keys to agents and activate the policy again."}
            </Box>
          )}
          {view.enabled && (
            <Box
              component="span"
              display="block"
              data-testid="admission-caps-on-notice"
            >
              {CAPS_ON_MESSAGE}
            </Box>
          )}
        </Alert>
      )}
    </Stack>
  );
}
AdmissionPolicySummary.propTypes = {
  config: PropTypes.object,
  keyNames: PropTypes.object,
  // Whether the reader may add caps; the empty line says who can otherwise.
  canEdit: PropTypes.bool,
  emptyActionDisabledReason: PropTypes.node,
  // The action that adds caps, shown inside the empty tile.
  emptyAction: PropTypes.node,
};
