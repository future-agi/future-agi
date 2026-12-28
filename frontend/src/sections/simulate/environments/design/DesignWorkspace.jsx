import PropTypes from "prop-types";
import { useCallback, useMemo, useRef } from "react";
import { Alert, Box, Stack, Typography } from "@mui/material";
import ChatSplitPane from "../components/ChatSplitPane";
import BuilderConsole from "../buildEnvironment/console/BuilderConsole";
import DesignReview from "./DesignReview";
import SourceReviewDesign from "./SourceReviewDesign";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import { ROLES } from "../workspace/sources/sources.constants";
import ChatMarkdown from "../buildEnvironment/console/ChatMarkdown";
import { LineActions } from "../workspace/designReview/ReviewLine";
import RuleEditor from "../workspace/designReview/RuleEditor";
import UndoButton from "../workspace/designReview/UndoButton";
import RemoveImpactDialog from "../workspace/designReview/RemoveImpactDialog";
import {
  REVIEW_COPY,
  SOURCE_LABEL,
} from "../workspace/designReview/designReview.constants";
import useScratchDesignEdits, {
  SCRATCH_COPY,
  answersApprove,
  ruleParts,
} from "./useScratchDesignEdits";

const shortName = (item) => String(item).split("(")[0].trim();
const NAMED = new Set(["records", "tools", "people"]);

function withApproveRoutedTo(turns, question, approve) {
  const questionId = question?.message_id;
  if (!Array.isArray(turns) || !questionId) return turns;
  return turns.map((turn) =>
    turn.steps?.some(
      (step) => step.kind === "ask" && step.replyTo === questionId,
    )
      ? {
          ...turn,
          steps: turn.steps.map((step) =>
            step.kind === "ask" &&
            step.replyTo === questionId &&
            !step.resolved &&
            step.onSubmit
              ? {
                  ...step,
                  onSubmit: (answers) =>
                    answersApprove(question, (answers || []).join(", "))
                      ? approve()
                      : step.onSubmit(answers),
                }
              : step,
          ),
        }
      : turn,
  );
}

const CHANNELS = { chat: "Chat", voice: "Voice" };

// The agent types; the builder takes chat and voice only for now.
const AGENT_TYPES = [
  { id: "chat", label: "Chat", available: true },
  { id: "voice", label: "Voice call", available: true },
  { id: "cli", label: "Coding agent", available: false, note: "Not yet" },
  { id: "browser", label: "Browser agent", available: false, note: "Not yet" },
];
const TYPE_IDS = ["chat", "voice"];

function ProposedPlan({
  question,
  typeAsk,
  canEdit,
  send,
  busy,
  requirements,
  modality,
  sourceReviewId,
  edits,
}) {
  // No question yet: the builder is still drafting, so every part is read.
  const proposal = question?.design_proposal;
  // The builder couldn't tell the type, so its question offers the types
  // instead of "Build this".
  const askingType =
    Boolean(typeAsk) ||
    (Boolean(proposal) &&
      !proposal.modality &&
      (question.options || []).some((o) => TYPE_IDS.includes(o?.id)));
  // A removed item keeps its place, with its Undo, until the design is approved.
  const removalAt = (section, index) =>
    edits.removedItems.find(
      (one) => one.section === section && one.index === index,
    ) || null;
  const names = (items = [], section) =>
    items.map((name, index) => ({
      name,
      index,
      removed: removalAt(section, index),
    }));
  const texts = (items = [], section) =>
    items.map((text, index) => ({
      text,
      index,
      removed: removalAt(section, index),
    }));
  const review = useEnvironmentSourceReview(sourceReviewId);
  const sources = (
    review.data?.state === "accepted" ? review.data.preview?.sources || [] : []
  )
    .filter((source) => source.pin?.source_id && source.filename)
    .map((source) => ({
      id: source.pin.source_id,
      name: source.filename,
      role: ROLES.find((role) => role.id === source.pin.role)?.label,
      visibility: source.visibility,
      reviewed: true,
    }));
  const rules = texts(proposal?.rules, "rules").map((rule) => {
    const { index } = rule;
    const { text, kind, tag } = ruleParts(rule.text);
    const withKind = (src) => [src, kind].filter(Boolean).join(" · ");
    const reworded = edits.ruleText(index);
    if (reworded !== undefined)
      return {
        ...rule,
        text: ruleParts(reworded).text,
        tag,
        src: withKind(SOURCE_LABEL.your_change),
      };
    const locations = (proposal.rule_sources || []).filter(
      (ref) =>
        ref.rule_index === index &&
        Number.isInteger(ref.page) &&
        ref.page > 0 &&
        sources.some(
          (source) =>
            source.id === ref.source_id &&
            source.visibility === "agent_visible",
        ),
    );
    return {
      ...rule,
      text,
      tag,
      sourceIds: locations.map((ref) => ref.source_id),
      src: withKind(
        locations
          .map(
            (ref) =>
              `From ${sources.find((source) => source.id === ref.source_id).name} · page ${ref.page}`,
          )
          .join(", "),
      ),
    };
  });
  const fileNames = sources.map((source) => source.name).join(", ");
  // With a review, its file names load after the page; until then name no files.
  const readingNames =
    fileNames || (sourceReviewId ? "the sources" : "your brief");
  const summary = {
    // Nothing to review until the proposal arrives.
    title: question ? undefined : "Drafting the design",
    structured: !question || Boolean(proposal),
    brief: {
      description: proposal
        ? [proposal.one_liner, proposal.summary].filter(Boolean).join("\n\n")
        : question?.prompt || requirements,
      channel: CHANNELS[modality] || modality || "Not decided yet",
      // Proposed with its reason, or asked. A design started with a type
      // (from an agent or a template) keeps it.
      agentType:
        proposal?.modality || askingType
          ? {
              askId: (typeAsk || question).message_id,
              value: proposal?.modality || null,
              reason: proposal?.modality_reason || null,
              options: AGENT_TYPES,
              fixed: Boolean(modality),
              onPick: (option) =>
                send(
                  askingType
                    ? option.label
                    : `Revise the design. Agent type: ${option.label}`,
                ),
            }
          : null,
      sourcesLine: sourceReviewId
        ? "Reviewed source material"
        : "None selected",
    },
    records: names(proposal?.records, "records"),
    tools: names(proposal?.tools, "tools"),
    rules,
    people: names(proposal?.people, "people"),
    scenarios: texts(proposal?.use_cases, "use_cases").filter(
      (one) => !one.removed,
    ),
    deps: (proposal?.dependencies || []).map((request) => ({
      id: request,
      request,
    })),
    readingParts: question ? [] : ["records", "tools", "rules", "people"],
    readingNames,
    readingLine: typeAsk
      ? "Pick the agent type, here or in the chat. The builder drafts the design once it knows."
      : fileNames || !sourceReviewId
        ? `The builder is drafting the design from ${readingNames}. Nothing is built until you approve it.`
        : "The builder is drafting the design. Nothing is built until you approve it.",
    sources,
    unusable: [],
    approveBlocked:
      Boolean(proposal?.dependencies?.length) ||
      askingType ||
      (Boolean(question) && !edits.canApprove),
    approveNote: askingType
      ? "Pick the agent type. The builder finishes the design with it, then you approve."
      : null,
  };
  const rowActions = (section, item) => {
    if (!edits.editable) return null;
    const name = NAMED.has(section)
      ? shortName(item.name)
      : section === "rules"
        ? REVIEW_COPY.ruleN(item.index + 1)
        : SCRATCH_COPY.kind[section].toLowerCase();
    if (item.removed)
      return (
        <Box sx={{ ml: 1, flexShrink: 0 }}>
          <UndoButton
            label={name}
            busy={edits.pending}
            onClick={() => edits.undo(item.removed.editId)}
          />
        </Box>
      );
    return (
      <LineActions
        onEdit={
          section === "rules"
            ? () => edits.setEditingRule(item.index)
            : undefined
        }
        editLabel={REVIEW_COPY.editNamed(name)}
        onRemove={() => edits.remove(section, item.index, name)}
        removeLabel={REVIEW_COPY.removeNamed(name)}
        disabled={edits.pending}
      />
    );
  };
  const rowEditor = (section, item) =>
    section === "rules" && edits.editingRule === item.index ? (
      <RuleEditor
        key={`rule-${item.index}-edit`}
        rule={item}
        busy={edits.pending}
        onCancel={() => edits.setEditingRule(null)}
        onSave={(text) => edits.saveRule(item.index, `${text}${item.tag}`)}
      />
    ) : null;
  return (
    <>
      {edits.editsNotApplied && (
        <Alert severity="info">
          {SCRATCH_COPY.editsNotApplied}
          {edits.refusalReason ? ` ${edits.refusalReason}` : ""}
        </Alert>
      )}
      <DesignReview
        live
        disabled={busy || !canEdit || edits.pending || edits.approved}
        viewerLocked={!canEdit}
        approveHint={
          edits.editingRule !== null ? REVIEW_COPY.finishEditing : ""
        }
        draft={{ description: requirements, files: [] }}
        summary={summary}
        rowActions={rowActions}
        rowEditor={rowEditor}
        afterParts={
          <RemoveImpactDialog
            pending={edits.confirmRemove}
            busy={edits.pending}
            onClose={edits.closeConfirm}
            onConfirm={edits.confirm}
          />
        }
        onApprove={edits.approve}
        onDepChoice={(dependency, choice) =>
          send(
            "Revise the design. " +
              (choice === "simulate"
                ? "Simulate this dependency: "
                : "Leave out this dependency: ") +
              dependency,
          )
        }
      />
    </>
  );
}
ProposedPlan.propTypes = {
  question: PropTypes.object,
  typeAsk: PropTypes.object,
  canEdit: PropTypes.bool,
  send: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  requirements: PropTypes.string,
  modality: PropTypes.string,
  sourceReviewId: PropTypes.string,
  edits: PropTypes.object.isRequired,
};

/**
 * @typedef {object} DesignWorkspaceProps
 * @property {string} [envId]
 * @property {import("../workspace/shell/workspaceShell.types").WorkspaceChat} chat
 * @property {boolean} [canEdit]
 * @property {import("src/generated/api-contracts/api.schemas").HarnessConversationBlockingInputApi | null} [question]
 * @property {import("src/generated/api-contracts/api.schemas").HarnessConversationBlockingInputApi | null} [typeAsk]
 * @property {boolean} [drafting]
 * @property {import("react").ReactNode} [review]
 * @property {string | null} [reviewChatEmpty]
 * @property {string | null} [reviewChatFrozenReason]
 * @property {import("react").ReactNode} [progress]
 * @property {string} [requirements]
 * @property {string} [modality]
 * @property {string | null} [sourceReviewId]
 * @property {boolean} [designBuild]
 * @property {{ definitionId: string, versionId: string } | null} [agent]
 */

/** @param {DesignWorkspaceProps} props */
export default function DesignWorkspace({
  envId,
  chat,
  canEdit,
  question,
  typeAsk = null,
  drafting,
  review,
  reviewChatEmpty = null,
  reviewChatFrozenReason = null,
  progress,
  requirements,
  modality,
  sourceReviewId,
  designBuild = true,
  agent = null,
}) {
  const busy = Boolean(chat.running || chat.frozen);
  const edits = useScratchDesignEdits({
    envId,
    question,
    canEdit,
    busy,
    send: chat.send,
  });
  const approveRef = useRef(edits.approve);
  approveRef.current = edits.approve;
  const approve = useCallback(() => approveRef.current(), []);
  const { offered } = edits;
  const turns = useMemo(
    () =>
      offered ? withApproveRoutedTo(chat.turns, question, approve) : chat.turns,
    [offered, chat.turns, question, approve],
  );
  return (
    <Box sx={{ flex: 1, minHeight: 0 }}>
      <ChatSplitPane
        busy={chat.running || chat.inFlight}
        chat={({ collapse, open, collapseRef }) => (
          <BuilderConsole
            emptyMessage={
              review
                ? reviewChatEmpty ||
                  "The builder starts after source review. Check the status of your files beside this conversation."
                : undefined
            }
            turns={turns}
            running={chat.running}
            working={chat.working}
            onSend={chat.send}
            onStop={chat.stop}
            canStop={chat.canStop}
            stopping={chat.stopping}
            frozen={Boolean(review) || !canEdit || chat.frozen}
            frozenReason={
              review
                ? reviewChatFrozenReason ||
                  "Review the sources to start the builder."
                : chat.frozenReason
            }
            unavailable={chat.unavailable}
            answerWithOptions={chat.answerWithOptions}
            onCollapse={collapse}
            collapseRef={collapseRef}
            active={open}
          />
        )}
      >
        <Stack spacing={2} sx={{ p: 3, height: "100%", overflowY: "auto" }}>
          {review ? (
            <SourceReviewDesign
              requirements={requirements}
              modality={modality}
              review={review}
              designBuild={designBuild}
              agent={agent}
            />
          ) : question || drafting ? (
            // One page from drafting to the proposal, so the parts fade in as they arrive.
            <ProposedPlan
              question={question}
              typeAsk={typeAsk}
              requirements={requirements}
              modality={modality}
              sourceReviewId={sourceReviewId}
              canEdit={canEdit}
              send={chat.send}
              busy={busy}
              edits={edits}
            />
          ) : (
            <>
              {requirements && (
                <Box>
                  <Typography variant="h6">Requested environment</Typography>
                  <ChatMarkdown text={requirements} />
                </Box>
              )}
              {progress}
            </>
          )}
        </Stack>
      </ChatSplitPane>
    </Box>
  );
}
DesignWorkspace.propTypes = {
  envId: PropTypes.string,
  chat: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
  question: PropTypes.object,
  // The builder's open agent type question, before its first proposal.
  typeAsk: PropTypes.object,
  // The builder asking which kind of agent the environment tests.
  drafting: PropTypes.bool,
  review: PropTypes.node,
  reviewChatEmpty: PropTypes.string,
  reviewChatFrozenReason: PropTypes.string,
  progress: PropTypes.node,
  requirements: PropTypes.string,
  modality: PropTypes.string,
  sourceReviewId: PropTypes.string,
  designBuild: PropTypes.bool,
  agent: PropTypes.shape({
    definitionId: PropTypes.string,
    versionId: PropTypes.string,
  }),
};
