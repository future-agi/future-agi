import { useState } from "react";
import { extOf } from "./buildFiles";
import { useFileUploads } from "./useFileUploads";
import { POLICY_LABEL } from "../../../workspace/sources/sources.constants";

// The Knowledge base picker's pick as a source review's `knowledge_base` item,
// with the name it shows under.
export const knowledgeSelectionOf = ({
  kb,
  files,
  whole_collection: wholeCollection,
}) => ({
  selection: {
    kind: "knowledge_base",
    kb_id: kb.id,
    ...(wholeCollection
      ? { whole_collection: true }
      : { file_ids: files.map(({ id }) => id) }),
  },
  name: kb.name,
  label: wholeCollection
    ? kb.name
    : `${kb.name} (${files.length} file${files.length === 1 ? "" : "s"})`,
});

export default function useBuildSources() {
  const uploads = useFileUploads();
  const [knowledge, setKnowledge] = useState([]);
  const [policy, setPolicy] = useState({});
  const addKnowledgeSelection = (selection, label, name) => {
    setKnowledge((current) => [
      ...current.filter((item) => item.selection.kb_id !== selection.kb_id),
      { selection, label, name },
    ]);
  };
  const documentIds = uploads.done.map(({ documentId }) => documentId);
  const selection =
    documentIds.length || knowledge.length
      ? {
          document_ids: documentIds,
          document_purposes: Object.fromEntries(
            documentIds.filter((id) => policy[id]).map((id) => [id, "policy"]),
          ),
          knowledge_base: knowledge.map(({ selection: item }) => item),
        }
      : undefined;

  return {
    uploads: {
      ...uploads,
      files: uploads.files.map((file) => ({
        ...file,
        roleLabel: policy[file.documentId]
          ? POLICY_LABEL
          : ["csv", "tsv", "json", "jsonl", "xlsx"].includes(extOf(file.name))
            ? "Records"
            : "Reference",
      })),
    },
    knowledge,
    policy,
    setPolicy,
    selection,
    blocked: Boolean(uploads.uploading.length || uploads.failed.length),
    clear: () => {
      uploads.files.forEach(({ id }) => uploads.remove(id));
      setKnowledge([]);
      setPolicy({});
    },
    addKnowledgeSelection,
    addKnowledge: (pick) => {
      const { selection, label, name } = knowledgeSelectionOf(pick);
      addKnowledgeSelection(selection, label, name);
    },
    removeKnowledge: (id) => {
      setKnowledge((current) =>
        current.filter(({ selection }) => selection.kb_id !== id),
      );
    },
  };
}
