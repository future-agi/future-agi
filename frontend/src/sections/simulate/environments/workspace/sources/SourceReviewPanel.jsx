import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Checkbox,
  CircularProgress,
  Collapse,
  FormControlLabel,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { visuallyHidden } from "@mui/utils";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import {
  useAcceptSourceReview,
  useCancelSourceReview,
  useEnvironmentSourceReview,
  useReprepareEnvironmentSourceReview,
} from "src/api/simulate-environments/sourceImports";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import {
  buildSourceReview,
  checkableRuleIds,
  readableField,
  reviewItems,
  sourceAcceptanceErrorMessage,
  sourceDiagnosticMessage,
} from "./importSourceReview";
import {
  failureDiagnosticKey,
  isFailureDiagnostic,
} from "../designReview/designReview.utils";
import PersonalDataChoice from "./PersonalDataChoice";
import { PERSONAL_CHOICES } from "./personalData";
import ProposalItem from "./ProposalItem";
import { ProposalGroupHeading } from "./ProposalsDrawer";
import { groupProposals } from "./proposals";
import {
  ReviewedColumns,
  ReviewedRecords,
  SourceRepairs,
} from "./ReviewedSource";
import { suggestedRepair } from "./sourceRepairs";
import SourceScenarioGeneration from "./SourceScenarioGeneration";
import useSessionState from "./useSessionState";
import { SOURCE_VISIBILITY_COPY as VISIBILITY } from "./sources.constants";
import { ToggleRow } from "../../buildDrawer/forms/formBits";

const unfinished = ["reading", "needs_repair", "ready", "accepting"];
// What each personal data choice sends: a records mode, or a text reprepare field.
const RECORD_MODES = {
  keep: "keep",
  replace: "synthetic_replace",
  none: "none",
};
const TEXT_REPAIRS = {
  keep: "keep_text_sources",
  replace: "synthetic_text_sources",
  remove: "redact_text_sources",
};
const TEXT_NOTES = {
  keep: "The details stay in the text as they are.",
  replace: "Emails and phone numbers are swapped for made-up ones.",
};
const TEXT_CHOICE_NOTES = PERSONAL_CHOICES.filter(
  (one) => one.id in TEXT_REPAIRS,
).map((one) => ({
  id: one.id,
  label: one.id === "replace" ? "Replace" : one.label,
  note: TEXT_NOTES[one.id] ?? one.note,
}));
const toggled = (items, value, checked) =>
  checked ? [...items, value] : items.filter((item) => item !== value);

function ShowMore({ label, children }) {
  const [open, setOpen] = useState(false);
  const timeout = usePrefersReducedMotion() ? 0 : "auto";
  return (
    <>
      {/* A span, so a read-only review's disabled fieldset doesn't disable reading. */}
      <ButtonBase
        component="span"
        role="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        sx={{
          alignSelf: "flex-start",
          typography: "s3",
          color: "primary.main",
        }}
      >
        {label}
      </ButtonBase>
      <Collapse in={open} timeout={timeout} unmountOnExit>
        {children}
      </Collapse>
    </>
  );
}
ShowMore.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

function SourceReviewEditor({
  review,
  canEdit,
  acceptLabel,
  onAccepted,
  onAccepting,
  onCancelled,
  defaultPersonalDataMode,
  compact,
  readingNames = [],
  onRepair,
  rereadByButton,
  onReprepare,
  stale,
  actionsEl,
  inlineActions,
  onShown,
  onAcceptable,
  onApprovalStateChange,
  serverApplying = false,
  suppressAcceptanceError = false,
  suppressedFailureDiagnostics = [],
}) {
  const { id, state, revision, draft_digest: digest, preview, scope } = review;
  // A page with its own header shows Cancel and Approve there, not at the foot.
  const withActions = (node) =>
    actionsEl ? createPortal(node, actionsEl) : node;
  // An accept answers "accepting" and finishes in the background; the panel
  // calls onAccepted once the polled review says "accepted".
  const accept = useAcceptSourceReview((result, request) =>
    result.state === "accepted"
      ? onAccepted?.(result, request)
      : onAccepting?.(request),
  );
  const cancel = useCancelSourceReview(onCancelled);
  const reprepare = useReprepareEnvironmentSourceReview();
  const timeout = usePrefersReducedMotion() ? 0 : "auto";
  const accepting = accept.isPending || state === "accepting";
  // A request in flight; a review the server is still accepting can be cancelled.
  const requesting =
    accept.isPending || cancel.isPending || reprepare.isPending;
  const pending = accepting || requesting;
  const editable = canEdit && !pending && !stale && unfinished.includes(state);
  const error = accept.error || cancel.error || reprepare.error;
  const action = useRef();
  const sources = preview?.sources ?? [];
  // Prepare again re-reads files already shown: the button shows the wait, the old preview stays.
  const rereading =
    rereadByButton &&
    (reprepare.isPending || (state === "reading" && sources.length > 0));
  const applying = Boolean(
    rereading ||
      reprepare.isPending ||
      (state === "reading" &&
        (serverApplying ||
          review.applying ||
          Boolean(digest) ||
          sources.length > 0)),
  );
  const tables = preview?.destination_tables ?? scope.destination_tables ?? [];
  const inferRepairs = scope.kind !== "environment" && !scope.target_table;
  const diagnostics = preview?.diagnostics || [];
  const privateTextIds = new Set(
    sources
      .filter((s) => s.pin.role !== "seed_records")
      .map((s) => s.pin.source_id),
  );
  const privateText = new Set(
    diagnostics
      .filter(
        (d) =>
          d.code === "source_privacy_unresolved" &&
          privateTextIds.has(d.span?.source_id),
      )
      .map((d) => d.span?.source_id),
  );
  const hasRepairControls =
    tables.length > 0 ||
    (inferRepairs && sources.some((item) => item.fields?.length));
  const mappings = preview?.proposals?.field_mappings ?? [];
  const joins = preview?.proposals?.relationships ?? [];
  const suggestedTable = preview?.suggested_target_table;
  const draftKey = (name) => `source-review:${id}:${revision}:${name}`;
  const [table, setTable] = useSessionState(
    draftKey("table"),
    scope.target_table ||
      (tables.includes(suggestedTable) ? suggestedTable : ""),
  );
  const changingTable = tables.includes(table) && table !== scope.target_table;
  const [repairs, setRepairs] = useSessionState(draftKey("repairs"), () =>
    state === "needs_repair" && inferRepairs && !tables.length
      ? Object.fromEntries(
          sources
            .filter(
              ({ pin, fields }) =>
                pin?.role === "seed_records" && fields?.length,
            )
            .flatMap((source) => {
              const sid = source.pin.source_id;
              const repair = suggestedRepair(
                source,
                (preview?.destination_schema?.repair_choices || []).filter(
                  (c) => c.source_id === sid,
                ),
              );
              return Object.keys(repair).length
                ? [[sid, { source_id: sid, ...repair }]]
                : [];
            }),
        )
      : {},
  );
  const [mappingIndexes, setMappingIndexes] = useState(() =>
    mappings.map((_, index) => index),
  );
  const [stableIndexes, setStableIndexes] = useState(() =>
    mappings.flatMap(({ mapping }, index) =>
      mapping.is_stable_id ? [index] : [],
    ),
  );
  // A repair remounts the review, so ticks before it are only decided once it's ready.
  const rulesHidden = ["reading", "needs_repair"].includes(state);
  // An accepted review shows what was accepted; an open one starts with every
  // checkable rule ticked; a cancelled or expired one adds nothing.
  const [ruleIds, setRuleIds] = useSessionState(
    state === "accepted" || rulesHidden ? null : draftKey("rules"),
    () => {
      if (state === "accepted")
        return sources.flatMap((source) => source.accepted_rule_ids || []);
      return unfinished.includes(state) ? checkableRuleIds(preview) : [];
    },
  );
  const [joinIndexes, setJoinIndexes] = useState([]);
  // A text choice is one-way, so a pick is only applied on Apply.
  const [textChoices, setTextChoices] = useSessionState(draftKey("text"), () =>
    Object.fromEntries([...privateText].map((sid) => [sid, "replace"])),
  );
  const [testedAgent, setTestedAgent] = useSessionState(
    draftKey("visible"),
    true,
  );
  const [personalDataModes, setPersonalDataModes] = useSessionState(
    draftKey("personal"),
    {},
  );
  const defaultPersonalMode = defaultPersonalDataMode || "synthetic_replace";
  const suspectedPersonalBySource = new Map(
    sources
      .filter(({ pin }) => pin?.role === "seed_records")
      .map(({ pin, fields = [] }) => [
        pin.source_id,
        new Set(
          fields
            .filter((field) => field.personal_data_suspected)
            .map((field) => field.source_field),
        ),
      ]),
  );
  const isPersonalMapping = (item) =>
    Boolean(
      item?.mapping?.personal_data ||
        suspectedPersonalBySource
          .get(item?.source_id)
          ?.has(item?.mapping?.source_field),
    );
  const flaggedRecordSources = new Set(
    mappings.filter(isPersonalMapping).map(({ source_id }) => source_id),
  );
  const resolvedPersonalDataModes = Object.fromEntries(
    [...flaggedRecordSources].map((sid) => [
      sid,
      personalDataModes[sid] ?? defaultPersonalMode,
    ]),
  );
  const pins = { reviewId: id, expected_revision: revision };
  const keyFor = (body) => {
    const signature = JSON.stringify(body);
    if (action.current?.signature !== signature) {
      action.current = { signature, key: harnessIdempotencyKey() };
    }
    return action.current.key;
  };
  const textSources = state === "needs_repair" ? [...privateText] : [];
  const textBody = textSources.reduce((body, sid) => {
    const field = TEXT_REPAIRS[textChoices[sid]];
    return field ? { ...body, [field]: [...(body[field] || []), sid] } : body;
  }, {});
  const schemaRepairs = Object.values(repairs).filter(
    (item) =>
      item.text_fields?.length ||
      item.identity_fields?.length ||
      item.separate_entity ||
      item.manual_relationships,
  );
  const repairBody = changingTable
    ? { target_table: table }
    : {
        ...(schemaRepairs.length ? { schema_repairs: schemaRepairs } : {}),
        ...textBody,
      };
  const fixCount = changingTable
    ? 1
    : schemaRepairs.length + Object.values(textBody).flat().length;
  const canRepair = fixCount > 0;
  const hasRepairButton =
    (state === "needs_repair" &&
      (canRepair || (tables.length > 0 && hasRepairControls))) ||
    (state === "ready" && changingTable) ||
    rereading;
  const repairLabel = rereading
    ? "Applying fixes"
    : changingTable || (tables.length > 0 && !fixCount)
      ? "Prepare for this table"
      : fixCount
        ? `Apply ${fixCount} ${fixCount === 1 ? "fix" : "fixes"}`
        : "Prepare again";
  const unmappedRecords = sources.filter(
    ({ pin }) =>
      pin?.role === "seed_records" &&
      !mappingIndexes.some(
        (index) => mappings[index]?.source_id === pin.source_id,
      ),
  );
  const missingIdentity = sources.filter(
    ({ pin }) =>
      pin.role === "seed_records" &&
      mappings.some((m) => m.source_id === pin.source_id) &&
      !mappingIndexes.some(
        (index) =>
          mappings[index].source_id === pin.source_id &&
          stableIndexes.includes(index),
      ),
  );
  const validJoin = ({ from_source_id, from_field, to_source_id, to_field }) =>
    mappingIndexes.some(
      (index) =>
        mappings[index].source_id === from_source_id &&
        mappings[index].mapping.target_field === from_field,
    ) &&
    stableIndexes.some(
      (index) =>
        mappings[index].source_id === to_source_id &&
        mappings[index].mapping.target_field === to_field,
    );
  const changeCount =
    sources.length +
    (rulesHidden ? 0 : ruleIds.length) +
    joinIndexes.filter((index) => validJoin(joins[index].relationship)).length;
  const canAccept =
    state === "ready" &&
    Boolean(digest && scope?.schema_digest) &&
    !unmappedRecords.length &&
    !missingIdentity.length &&
    !mappingIndexes.some(
      (index) =>
        isPersonalMapping(mappings[index]) &&
        !["keep", "synthetic_replace"].includes(
          resolvedPersonalDataModes[mappings[index].source_id],
        ),
    ) &&
    !changingTable;

  const doRepair = (body, byButton = false) => {
    onReprepare(byButton);
    reprepare
      .mutateAsync({
        ...pins,
        ...body,
        idempotency_key: keyFor(body),
      })
      .then((result) => {
        // An answer that skips reading leaves no re-read for the button to own.
        if (result.state !== "reading") onReprepare(false);
        const fixed = (body.schema_repairs || []).flatMap((repair) => {
          const remaining =
            result.preview?.destination_schema?.repair_choices || [];
          const pendingText = remaining
            .filter(
              (c) =>
                c.source_id === repair.source_id && c.decision === "keep_text",
            )
            .flatMap((c) => c.fields);
          return (repair.text_fields || []).filter(
            (field) => !pendingText.includes(field),
          );
        });
        onRepair(
          fixed.length
            ? `Stored ${fixed.length} ${fixed.length === 1 ? "column" : "columns"} as text: ${fixed.join(", ")}.`
            : "",
        );
      })
      // The mutation error is rendered in the review.
      .catch(() => onReprepare(false));
  };
  const acceptBody = () => ({
    expected_draft_digest: digest,
    expected_schema_digest: scope.schema_digest,
    decisions: buildSourceReview(preview, {
      acceptedMappingIndexes: mappingIndexes,
      stableMappingIndexes: stableIndexes,
      acceptedRuleIds: ruleIds,
      acceptedRelationshipIndexes: joinIndexes.filter((index) =>
        validJoin(joins[index].relationship),
      ),
      testedAgent,
      personalDataModes: resolvedPersonalDataModes,
    }),
  });
  const doAccept = () => {
    const body = acceptBody();
    accept.mutate({ ...pins, ...body, idempotency_key: keyFor(body) });
  };
  const acceptable =
    onAcceptable && canAccept ? JSON.stringify(acceptBody()) : "";
  const acceptKey = acceptable ? keyFor(JSON.parse(acceptable)) : "";
  const acceptableReady = Boolean(acceptable) && !pending && !stale;
  const policyRuleCount = rulesHidden ? 0 : ruleIds.length;
  useEffect(() => {
    if (!onAcceptable) return;
    onAcceptable({
      state,
      ready: acceptableReady,
      policyRuleCount,
      body: acceptable
        ? {
            review_id: id,
            expected_revision: revision,
            ...JSON.parse(acceptable),
            idempotency_key: acceptKey,
          }
        : null,
    });
    return () => onAcceptable(null);
  }, [
    onAcceptable,
    state,
    acceptable,
    acceptKey,
    acceptableReady,
    policyRuleCount,
    id,
    revision,
  ]);
  useEffect(() => {
    if (!onApprovalStateChange) return undefined;
    onApprovalStateChange({
      reviewId: id,
      state,
      canAccept,
      accepting,
      applying,
      cancelling: cancel.isPending,
      pending,
      stale: Boolean(stale),
    });
    return () => onApprovalStateChange(null);
  }, [
    onApprovalStateChange,
    id,
    state,
    canAccept,
    accepting,
    applying,
    cancel.isPending,
    pending,
    stale,
  ]);
  const changeRepair = (sourceId, field, value) =>
    setRepairs((current) => ({
      ...current,
      [sourceId]: { ...current[sourceId], source_id: sourceId, [field]: value },
    }));

  const renderRecords = (source) => {
    const { pin, filename, fields = [], row_count: rows } = source;
    const sid = pin.source_id;
    const choices = (preview?.destination_schema?.repair_choices || []).filter(
      (c) => c.source_id === sid,
    );
    const needsIdentity = missingIdentity.some(
      (item) => item.pin.source_id === sid,
    );
    const columns = fields.length > 0 && (
      <ReviewedColumns
        source={source}
        mappings={mappings}
        selected={mappingIndexes}
        stable={stableIndexes}
        onStable={
          state === "ready"
            ? (i, on) => setStableIndexes(toggled(stableIndexes, i, on))
            : undefined
        }
        joins={joins}
        onInclude={
          state === "ready"
            ? (i, on) => setMappingIndexes(toggled(mappingIndexes, i, on))
            : undefined
        }
      />
    );
    return (
      <Stack key={sid} spacing={1} sx={{ pb: 1.5 }}>
        <Stack
          direction={compact ? "row" : "column"}
          alignItems={compact ? "baseline" : undefined}
          spacing={compact ? 1 : 0}
        >
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>
            {filename}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Structured scenario data
            {rows != null &&
              ` · ${rows} rows · ${source.field_count ?? fields.length} columns`}
            {scope.target_table && ` · Table: ${scope.target_table}`}
          </Typography>
        </Stack>
        {!compact && <ReviewedRecords source={source} />}
        {state === "needs_repair" &&
          inferRepairs &&
          !tables.length &&
          fields.length > 0 && (
            <SourceRepairs
              source={source}
              choices={choices}
              repair={repairs[sid] || {}}
              change={(key, value) => changeRepair(sid, key, value)}
              editable={editable}
            />
          )}
        {(!compact || needsIdentity) && columns}
        {compact && fields.length > 0 && (
          <ShowMore label="Show records">
            {/* A long file scrolls inside its own box. */}
            <Stack
              spacing={1}
              sx={{ mt: 1, maxHeight: 360, overflowY: "auto", pr: 1 }}
            >
              <ReviewedRecords source={source} />
              {!needsIdentity && columns}
            </Stack>
          </ShowMore>
        )}
      </Stack>
    );
  };
  const renderPersonal = ({ id: itemId, sourceId: sid, title }) => {
    const mode = resolvedPersonalDataModes[sid];
    const selectedPersonal = mappings.filter(
      (m, i) =>
        m.source_id === sid &&
        isPersonalMapping(m) &&
        mappingIndexes.includes(i),
    );
    const privacyPages = [
      ...new Set(
        diagnostics
          .filter(
            (d) =>
              d.code === "source_privacy_unresolved" &&
              d.span?.source_id === sid,
          )
          .map((d) => d.span.page)
          .filter(Boolean),
      ),
    ];
    return (
      <Stack key={itemId} spacing={0.5} sx={{ pb: 1.5 }}>
        <Typography sx={{ typography: "s1", fontWeight: 500 }}>
          {title}
        </Typography>
        {privateText.has(sid) ? (
          <>
            <PersonalDataChoice
              compact
              vertical
              choice={textChoices[sid]}
              notes={TEXT_NOTES}
              availableChoices={Object.keys(TEXT_REPAIRS)}
              readOnly={!editable}
              onChoose={(choice) =>
                setTextChoices({ ...textChoices, [sid]: choice })
              }
            />
            <ShowMore label="About these choices">
              <Stack spacing={0.5} sx={{ mt: 0.5 }}>
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  An email address or phone number was detected
                  {privacyPages.length
                    ? ` on ${privacyPages.length === 1 ? "page" : "pages"} ${privacyPages.join(", ")}`
                    : ""}
                  . Keep, replace or remove those details, or upload a sanitized
                  file.
                </Typography>
                {TEXT_CHOICE_NOTES.map((one) => (
                  <Typography
                    key={one.id}
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    <Box component="span" sx={{ color: "text.primary" }}>
                      {one.label}:
                    </Box>{" "}
                    {one.note}
                  </Typography>
                ))}
              </Stack>
            </ShowMore>
          </>
        ) : (
          <>
            <Typography variant="body2">
              Fields marked as personal must be kept, replaced or excluded.
            </Typography>
            <PersonalDataChoice
              compact
              choice={Object.keys(RECORD_MODES).find(
                (choice) => RECORD_MODES[choice] === mode,
              )}
              availableChoices={[
                "keep",
                "replace",
                ...(selectedPersonal.length ? [] : ["none"]),
              ]}
              onChoose={(choice) =>
                setPersonalDataModes({
                  ...personalDataModes,
                  [sid]: RECORD_MODES[choice],
                })
              }
            />
          </>
        )}
      </Stack>
    );
  };
  const renderItem = (item) => {
    if (item.kind === "table") return renderRecords(item.source);
    if (item.kind === "personal") return renderPersonal(item);
    // A policy file's reference row counts the rules the person still has ticked.
    const shown =
      item.kind === "reference" && !rulesHidden
        ? {
            ...item,
            graded: items.filter(
              (one) =>
                one.kind === "rule" &&
                one.cite?.sourceId === item.cite?.sourceId &&
                ruleIds.includes(one.id),
            ).length,
          }
        : item;
    return (
      <ProposalItem
        key={item.id}
        item={shown}
        inset={0}
        foldText={compact}
        hideCheckbox={rulesHidden}
        checked={ruleIds.includes(item.id)}
        onToggle={(event) =>
          setRuleIds(toggled(ruleIds, item.id, event.target.checked))
        }
      />
    );
  };
  // The text repair shows while the review waits on it; the records choice once mappings are ready.
  const items = reviewItems(preview, {
    testedAgent: state === "ready" ? testedAgent : undefined,
  }).filter(
    (item) =>
      item.kind !== "personal" ||
      (privateText.has(item.sourceId)
        ? state === "needs_repair"
        : state === "ready" &&
          Boolean(resolvedPersonalDataModes[item.sourceId])),
  );
  // Records files take the records group's place; their column controls carry the decision.
  const groups = groupProposals([
    ...items,
    ...sources
      .filter(({ pin }) => pin?.role === "seed_records")
      .map((source) => ({ id: source.pin.source_id, kind: "table", source })),
  ]);

  const acceptButtonVariant = changingTable ? "outlined" : "contained";

  return (
    <Stack spacing={2} sx={{ flex: 1 }}>
      {state === "reading" &&
        readingNames.length > 0 &&
        readingNames.map((name, index) => (
          <Typography key={index} role="status">
            Reading {name}…
          </Typography>
        ))}
      {state === "reading" && !readingNames.length && !rereading && (
        <Stack direction="row" alignItems="center" spacing={1} role="status">
          <CircularProgress size={16} />
          <Typography>
            {applying ? "Applying changes…" : "Reading sources…"}
          </Typography>
        </Stack>
      )}
      {reprepare.isPending && !rereading && (
        <Typography role="status">
          Preparing the revised source preview…
        </Typography>
      )}
      {rereading && (
        <Box role="status" sx={visuallyHidden}>
          Reading the sources again with your changes…
        </Box>
      )}
      {state === "accepted" && (
        <Alert severity="success">Source review accepted.</Alert>
      )}
      {!suppressAcceptanceError &&
        review.acceptance_error &&
        ["ready", "needs_repair"].includes(state) && (
          <Alert severity="error">
            {sourceAcceptanceErrorMessage(review.acceptance_error)}
          </Alert>
        )}
      {state === "cancelled" && (
        <Alert severity="info">Source review cancelled.</Alert>
      )}
      {state === "expired" && (
        <Alert severity="warning">
          Source review expired. Prepare a new review to use these sources.
        </Alert>
      )}
      {stale && unfinished.includes(state) && (
        <Alert severity="warning">
          The Environment changed. Cancel this review and prepare the sources
          again.
        </Alert>
      )}
      {error && (
        <Alert severity="error">
          {error.message ||
            error.detail ||
            "The source review could not be updated."}
        </Alert>
      )}
      <Stack
        component="fieldset"
        disabled={!editable}
        spacing={2}
        sx={{ border: 0, m: 0, p: 0, minWidth: 0 }}
      >
        {groups.length > 0 && (
          // onShown runs once the body has slid fully open, so its full height is there.
          <Collapse in appear timeout={timeout} onEntered={onShown}>
            {groups.map(({ group, items: inGroup }, index) => (
              <Box
                key={group}
                // Compact: the container already spaces the first heading from the line above.
                sx={
                  compact && index === 0
                    ? { "& > :first-child": { pt: 0 } }
                    : undefined
                }
              >
                <ProposalGroupHeading
                  group={group}
                  count={inGroup.length}
                  first={index === 0}
                  flush={compact}
                  inset={0}
                />
                {inGroup.map(renderItem)}
              </Box>
            ))}
          </Collapse>
        )}
        {state === "ready" && (
          <ToggleRow
            title={VISIBILITY.title}
            body={VISIBILITY.value(testedAgent)}
            checked={testedAgent}
            onChange={setTestedAgent}
            disabled={!editable}
          />
        )}
        {tables.length > 0 && (
          <TextField
            select
            size="small"
            label="Scenario data table"
            helperText={
              suggestedTable && tables.includes(suggestedTable)
                ? `Suggested table: ${suggestedTable}`
                : "Choose the table these rows go into."
            }
            value={table}
            disabled={!editable}
            onChange={(event) => setTable(event.target.value)}
          >
            {tables.map((name) => (
              <MenuItem key={name} value={name}>
                {name}
              </MenuItem>
            ))}
          </TextField>
        )}
        {state === "ready" && (
          <>
            {missingIdentity.map(({ pin, filename }) => (
              <Alert key={pin.source_id} severity="warning">
                Choose a stable ID for {filename}. Select a mapped column with a
                unique value on every row. If no column qualifies, correct the
                file or choose another destination.
              </Alert>
            ))}
            {unmappedRecords.map(({ pin, filename }) => (
              <Alert key={pin.source_id} severity="warning">
                {mappings.some(({ source_id }) => source_id === pin.source_id)
                  ? `Select a field mapping for ${filename} to include its records.`
                  : `No fields in ${filename} match the destination table. ${tables.length > 1 ? "Choose another table above." : "Choose a file with matching columns."}`}
              </Alert>
            ))}
            {joins.map(({ relationship }, index) => (
              <FormControlLabel
                key={index}
                label={`${readableField(relationship.from_field)} → ${readableField(relationship.to_field)}`}
                control={
                  <Checkbox
                    disabled={!validJoin(relationship)}
                    checked={
                      validJoin(relationship) && joinIndexes.includes(index)
                    }
                    onChange={(event) =>
                      setJoinIndexes(
                        toggled(joinIndexes, index, event.target.checked),
                      )
                    }
                  />
                }
              />
            ))}
          </>
        )}
      </Stack>
      {(() => {
        const suppressedFailureKeys = new Set(
          (suppressedFailureDiagnostics || []).map(failureDiagnosticKey),
        );
        return Array.from(
          new Set(
            diagnostics
              .filter((item) => {
                if (item.code === "source_schema_ambiguous" && tables.length)
                  return false;
                if (
                  item.code === "source_schema_needs_repair" &&
                  preview?.destination_schema?.repair_choices?.some(
                    (c) => c.source_id === item.span?.source_id,
                  )
                )
                  return false;
                if (
                  item.code === "source_privacy_unresolved" &&
                  sources.some(
                    (s) =>
                      s.pin.source_id === item.span?.source_id &&
                      s.pin.role !== "seed_records",
                  )
                )
                  return false;
                if (
                  suppressedFailureKeys.size > 0 &&
                  isFailureDiagnostic(item) &&
                  suppressedFailureKeys.has(failureDiagnosticKey(item))
                )
                  return false;
                return true;
              })
              .map((item) => {
                const name = sources.find(
                  (s) => s.pin.source_id === item.span?.source_id,
                )?.filename;
                const message = sourceDiagnosticMessage(item);
                return name ? `${name} · ${message}` : message;
              }),
          ),
        );
      })().map((message) => (
        <Alert
          key={message}
          severity={state === "needs_repair" ? "warning" : "info"}
        >
          {message}
        </Alert>
      ))}
      {unfinished.includes(state) &&
        (!onAcceptable || hasRepairButton) &&
        withActions(
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={
              actionsEl
                ? undefined
                : {
                    py: 1.25,
                    borderTop: "1px solid",
                    borderColor: "divider",
                    justifyContent: "flex-end",
                    ...(!inlineActions && {
                      mt:
                        scope.kind === "environment"
                          ? "auto !important"
                          : undefined,
                      position: "sticky",
                      bottom: 0,
                      zIndex: 1,
                      bgcolor: "background.paper",
                    }),
                  }
            }
          >
            {!onAcceptable && (
              <Button
                variant="outlined"
                size="small"
                disabled={!canEdit || requesting}
                onClick={() =>
                  cancel.mutate({
                    ...pins,
                    expected_draft_digest: digest || null,
                  })
                }
              >
                {scope.kind === "environment" ? "Reject" : "Cancel review"}
              </Button>
            )}
            {textSources.length > 0 && (
              <Typography
                sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
              >
                Applied choices can&apos;t be changed in this review.
              </Typography>
            )}
            {hasRepairButton && (
              <LoadingButton
                variant="contained"
                color="primary"
                size="small"
                loading={rereading}
                disabled={!editable || !canRepair}
                onClick={() => doRepair(repairBody, true)}
              >
                {repairLabel}
              </LoadingButton>
            )}
            {!onAcceptable && (state === "ready" || state === "accepting") && (
              <Button
                variant={acceptButtonVariant}
                size="small"
                disabled={!editable || !canAccept}
                onClick={doAccept}
                startIcon={
                  accepting ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : undefined
                }
              >
                {accepting
                  ? scope.kind === "environment"
                    ? "Adding…"
                    : "Approving…"
                  : scope.kind === "environment"
                    ? `Add ${changeCount} ${changeCount === 1 ? "change" : "changes"}`
                    : acceptLabel}
              </Button>
            )}
          </Stack>,
        )}
    </Stack>
  );
}

SourceReviewEditor.propTypes = {
  review: PropTypes.object.isRequired,
  acceptLabel: PropTypes.string.isRequired,
  canEdit: PropTypes.bool,
  onAccepted: PropTypes.func,
  // The accept request, when it answered "accepting".
  onAccepting: PropTypes.func,
  onCancelled: PropTypes.func,
  readingNames: PropTypes.arrayOf(PropTypes.string),
  compact: PropTypes.bool,
  onRepair: PropTypes.func.isRequired,
  // Prepare again started the last re-read, so its button shows the wait.
  rereadByButton: PropTypes.bool,
  // Told on each re-read whether Prepare again started it.
  onReprepare: PropTypes.func.isRequired,
  stale: PropTypes.bool,
  actionsEl: PropTypes.object,
  // In a chat card the footer follows the review instead of sticking to the scroll box.
  inlineActions: PropTypes.bool,
  // Called once the review's body has drawn in full.
  onShown: PropTypes.func,
  defaultPersonalDataMode: PropTypes.oneOf(Object.values(RECORD_MODES)),
  // Another page's button accepts: reports { state, ready, body } and hides Cancel and Approve.
  onAcceptable: PropTypes.func,
  // Reports readiness of this panel's own Approve button without hiding it.
  onApprovalStateChange: PropTypes.func,
  // Server-known applying state (e.g. after reload while reprepare is running).
  serverApplying: PropTypes.bool,
  // True when an outer review stage already displays acceptance_error at the top.
  suppressAcceptanceError: PropTypes.bool,
  // Failure diagnostics already shown on an outer source list (avoid duplicates without hiding unmatched alerts).
  suppressedFailureDiagnostics: PropTypes.arrayOf(PropTypes.object),
};

/**
 * @typedef {object} SourceReviewApproval
 * @property {string} reviewId
 * @property {string} state
 * @property {boolean} canAccept
 * @property {boolean} accepting
 * @property {boolean} applying
 * @property {boolean} cancelling
 * @property {boolean} pending
 * @property {boolean} stale
 */

/**
 * @typedef {object} SourceReviewPanelProps
 * @property {string} reviewId
 * @property {string} ownerId
 * @property {{ environment_version_id?: string | null, draft?: { id?: string, revision?: number } | null }} [environmentBasis]
 * @property {string[]} [readingNames]
 * @property {boolean} [compact]
 * @property {string} [defaultPersonalDataMode]
 * @property {string} acceptLabel
 * @property {boolean} [canEdit]
 * @property {(review: object, request: object) => void} [onAccepted]
 * @property {() => void} [onCancelled]
 * @property {() => void} [onDismiss]
 * @property {Element | null} [actionsEl]
 * @property {boolean} [inlineActions]
 * @property {() => void} [onShown]
 * @property {(acceptable: object | null) => void} [onAcceptable]
 * @property {(approval: SourceReviewApproval | null) => void} [onApprovalStateChange]
 * @property {boolean} [serverApplying]
 * @property {boolean} [suppressAcceptanceError]
 * @property {object[]} [suppressedFailureDiagnostics]
 * @property {(byButton: boolean, revision: number) => void} [onApplying]
 */

/** @param {SourceReviewPanelProps} props */
export default function SourceReviewPanel({
  reviewId,
  ownerId,
  environmentBasis,
  onDismiss,
  onAccepted,
  onApplying,
  ...editor
}) {
  const [repairNotice, setRepairNotice] = useState(null);
  // A repair remounts the editor, so whether Prepare again started the re-read is kept here.
  const [rereadBy, setRereadBy] = useState(null);
  const query = useEnvironmentSourceReview(reviewId);
  const review = query.data;
  // The accept request whose background apply is still running.
  const waiting = useRef(null);
  useEffect(() => {
    if (!waiting.current || review?.state === "accepting") return;
    const request = waiting.current;
    waiting.current = null;
    if (review?.state === "accepted") onAccepted?.(review, request);
  }, [review, onAccepted]);
  // Once that re-read lands, a later one (a file added to the review) isn't the button's.
  const wasReading = useRef(false);
  useEffect(() => {
    if (wasReading.current && review?.state !== "reading") setRereadBy(null);
    wasReading.current = review?.state === "reading";
  }, [review?.state]);
  if (query.isError) {
    return (
      <Stack spacing={1}>
        <Alert severity="error">
          {query.error?.message || "The source review could not be opened."}
        </Alert>
        <Box>
          <Button variant="outlined" onClick={query.refetch}>
            Retry
          </Button>
          {onDismiss && <Button onClick={onDismiss}>Close</Button>}
        </Box>
      </Stack>
    );
  }
  if (!review || !query.isFetchedAfterMount)
    return <Typography role="status">Opening source review…</Typography>;
  if (review.scope.id !== ownerId) {
    return (
      <Alert severity="error">
        This review belongs to a different Environment.
      </Alert>
    );
  }
  const stale =
    environmentBasis &&
    (review.scope.environment_version_id !==
      environmentBasis.environment_version_id ||
      review.scope.draft?.id !== environmentBasis.draft?.id ||
      review.scope.draft?.revision !== environmentBasis.draft?.revision);
  return (
    <>
      {repairNotice?.id === reviewId && repairNotice.message && (
        <Alert severity="success" role="status">
          {repairNotice.message}
        </Alert>
      )}
      <SourceReviewEditor
        onRepair={(message) => setRepairNotice({ id: reviewId, message })}
        rereadByButton={rereadBy === reviewId}
        onReprepare={(byButton) => {
          setRereadBy(byButton ? reviewId : null);
          onApplying?.(byButton, review.revision);
        }}
        key={`${review.id}:${review.revision}:${review.draft_digest || ""}:${review.state === "reading" ? 0 : 1}`}
        review={review}
        stale={stale}
        onAccepted={onAccepted}
        onAccepting={(request) => {
          waiting.current = request;
        }}
        {...editor}
      />
      {review.state === "accepted" && review.scenario_generation ? (
        <SourceScenarioGeneration review={review} onDismiss={onDismiss} />
      ) : onDismiss && !unfinished.includes(review.state) ? (
        <Button onClick={onDismiss}>Close</Button>
      ) : null}
    </>
  );
}

SourceReviewPanel.propTypes = {
  reviewId: PropTypes.string.isRequired,
  ownerId: PropTypes.string.isRequired,
  environmentBasis: PropTypes.object,
  readingNames: PropTypes.arrayOf(PropTypes.string),
  compact: PropTypes.bool,
  defaultPersonalDataMode: PropTypes.oneOf(Object.values(RECORD_MODES)),
  acceptLabel: PropTypes.string.isRequired,
  canEdit: PropTypes.bool,
  onAccepted: PropTypes.func,
  onCancelled: PropTypes.func,
  onDismiss: PropTypes.func,
  actionsEl: PropTypes.object,
  inlineActions: PropTypes.bool,
  onShown: PropTypes.func,
  onAcceptable: PropTypes.func,
  onApprovalStateChange: PropTypes.func,
  serverApplying: PropTypes.bool,
  suppressAcceptanceError: PropTypes.bool,
  suppressedFailureDiagnostics: PropTypes.arrayOf(PropTypes.object),
  onApplying: PropTypes.func,
};
