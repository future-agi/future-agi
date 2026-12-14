import { useCallback, useMemo, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  getDesignEditImpact,
  isDesignEditsClosed,
  useAddDesignEditLine,
  useApproveDesignWithEdits,
  useDesignEdits,
  useUndoDesignEditLine,
} from "src/api/simulate-environments/designEdits";
import { approveOption, optionAnswer, optionWords } from "./designQuestion";

export const SCRATCH_COPY = {
  designChanged:
    "This design changed since you opened it. Look it over again, then approve.",
  editsNotApplied:
    "The builder couldn't apply your changes and is proposing the design again. Make them again here, then approve.",
  kind: {
    records: "Record",
    tools: "Tool",
    rules: "Rule",
    people: "Person",
    use_cases: "Use case",
  },
  ruleKind: {
    agent_policy: "Agent rule",
    system_invariant: "World rule",
    configurable_environment_policy: "Setting",
  },
};

// The builder ends a rule with its kind in brackets: "… a phone call. (agent_policy)".
export function ruleParts(text) {
  const raw = String(text);
  const match = /\s*\(([a-z_]+)\)\s*$/.exec(raw);
  const kind = match && SCRATCH_COPY.ruleKind[match[1]];
  // `tag` goes back on a reworded rule, so the builder still knows its kind.
  return kind
    ? { text: raw.slice(0, match.index), kind, tag: match[0] }
    : { text: raw, kind: null, tag: "" };
}

const IMPACT_SECTIONS = new Set(["records", "tools"]);

const keyOf = (section, index) => `${section}:${index}`;

const showError = (error) =>
  enqueueSnackbar(errorMessage(error), { variant: "error" });

export function answersApprove(question, text) {
  const option = approveOption(question);
  return Boolean(option) && optionWords(option).includes(String(text).trim());
}

export function foldEdits(edits = []) {
  const removed = new Set();
  const reworded = new Map();
  edits.forEach((edit) => {
    if (edit.op === "remove") removed.add(keyOf(edit.section, edit.index));
    else if (edit.op === "edit") reworded.set(edit.index, edit.text);
  });
  return { removed, reworded };
}

export function removedLines(edits = [], proposal = {}) {
  return edits
    .filter((edit) => edit.op === "remove")
    .map((edit) => {
      const label = (proposal[edit.section] || [])[edit.index];
      return label === undefined
        ? null
        : {
            editId: edit.edit_id,
            section: edit.section,
            index: edit.index,
            label:
              edit.section === "rules" ? ruleParts(label).text : String(label),
          };
    })
    .filter(Boolean);
}

export default function useScratchDesignEdits({
  envId,
  question,
  canEdit,
  busy,
  send,
}) {
  const questionId = question?.message_id || null;
  const proposal = question?.design_proposal || null;
  const offered = Boolean(question?.design_edits?.accepted && proposal);
  const approveWith = approveOption(question);
  const query = useDesignEdits(envId, questionId, { enabled: offered });
  const addEdit = useAddDesignEditLine(envId, questionId);
  const undoEdit = useUndoDesignEditLine(envId, questionId);
  const approveEdits = useApproveDesignWithEdits(envId, questionId);
  const [editingRule, setEditingRule] = useState(null);
  const [checking, setChecking] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(null);
  const [sentEditsFor, setSentEditsFor] = useState(null);
  const approving = useRef(false);

  const data =
    offered &&
    query.data?.question_id === questionId &&
    query.data?.status === "awaiting_approval"
      ? query.data
      : null;
  const edits = useMemo(() => data?.edits || [], [data]);
  const { removed, reworded } = useMemo(() => foldEdits(edits), [edits]);
  const pending =
    addEdit.isPending ||
    undoEdit.isPending ||
    approveEdits.isPending ||
    checking;
  const editable = Boolean(
    canEdit && !busy && data?.accepted && !approveEdits.isSuccess,
  );

  const commitRemove = useCallback(
    ({ section, index }) =>
      addEdit.mutate({ op: "remove", section, index }, { onError: showError }),
    [addEdit],
  );

  const remove = async (section, index, name) => {
    if (!IMPACT_SECTIONS.has(section)) {
      commitRemove({ section, index });
      return;
    }
    setChecking(true);
    try {
      const impact = await getDesignEditImpact(envId, section, index);
      if (impact.tools.length || impact.rules.length)
        setConfirmRemove({ section, index, name, impact });
      else commitRemove({ section, index });
    } catch (error) {
      showError(error);
    } finally {
      setChecking(false);
    }
  };

  const saveRule = (index, text) =>
    addEdit.mutate(
      { op: "edit", section: "rules", index, text },
      { onSuccess: () => setEditingRule(null), onError: showError },
    );

  const undo = (editId) => undoEdit.mutate(editId, { onError: showError });

  const approve = async () => {
    if (!approveWith) return;
    if (!offered) {
      send(optionAnswer(approveWith));
      return;
    }
    if (approving.current) return;
    if (!data?.revision) {
      enqueueSnackbar(SCRATCH_COPY.designChanged, { variant: "info" });
      query.refetch();
      return;
    }
    approving.current = true;
    try {
      await approveEdits.mutateAsync(data.revision);
      if (edits.length) setSentEditsFor(questionId);
    } catch (error) {
      if (!isDesignEditsClosed(error)) showError(error);
    } finally {
      approving.current = false;
    }
  };

  return {
    offered,
    canApprove: Boolean(approveWith),
    editsNotApplied: Boolean(
      (sentEditsFor || query.data?.refused) &&
        proposal &&
        questionId !== sentEditsFor &&
        edits.length === 0,
    ),
    refusalReason: query.data?.refused?.message || "",
    editable,
    pending,
    removed,
    isRemoved: (section, index) => removed.has(keyOf(section, index)),
    ruleText: (index) => reworded.get(index),
    removedItems: removedLines(edits, proposal || {}),
    editingRule: editable ? editingRule : null,
    setEditingRule,
    remove,
    saveRule,
    undo,
    approve,
    approved: approveEdits.isSuccess,
    confirmRemove,
    closeConfirm: () => setConfirmRemove(null),
    confirm: (one) => {
      setConfirmRemove(null);
      commitRemove(one);
    },
  };
}
