export interface KnowledgePick {
  selection: { kb_id: string; [key: string]: unknown };
  name: string;
  label: string;
}

export interface ComposerState {
  draft: string;
  /** Suggestions pinned above the text, sent before it. */
  scaffolds: string[];
  files: File[];
  policyFiles: File[];
  knowledge: KnowledgePick[];
}

type ComposerAction =
  | { type: "draft"; value: string }
  | { type: "scaffold"; text: string }
  | { type: "unscaffold"; index: number }
  | { type: "attach"; files: File[] }
  | { type: "policy"; file: File; checked: boolean }
  | { type: "unattach"; index: number }
  | { type: "attachKnowledge"; item: KnowledgePick }
  | { type: "unattachKnowledge"; index: number }
  | { type: "clear" };

export const EMPTY_MESSAGE: ComposerState = {
  draft: "",
  scaffolds: [],
  files: [],
  policyFiles: [],
  knowledge: [],
};

// Not the build forms' by-name merge: a message can carry two files that share a name.
const sameFile = (a: File, b: File) => a.name === b.name && a.size === b.size;

export function composerReducer(
  state: ComposerState,
  action: ComposerAction,
): ComposerState {
  switch (action.type) {
    case "draft":
      return { ...state, draft: action.value };
    case "scaffold":
      return state.scaffolds.includes(action.text)
        ? state
        : { ...state, scaffolds: [...state.scaffolds, action.text] };
    case "unscaffold":
      return {
        ...state,
        scaffolds: state.scaffolds.filter((_, i) => i !== action.index),
      };
    // The same file picked twice is attached once.
    case "attach":
      return {
        ...state,
        files: [
          ...state.files,
          ...action.files.filter(
            (file, i) =>
              !state.files.some((one) => sameFile(one, file)) &&
              action.files.findIndex((one) => sameFile(one, file)) === i,
          ),
        ],
      };
    case "policy":
      return {
        ...state,
        policyFiles: action.checked
          ? [...state.policyFiles, action.file]
          : state.policyFiles.filter((f) => f !== action.file),
      };
    case "unattach":
      return {
        ...state,
        files: state.files.filter((_, i) => i !== action.index),
        policyFiles: state.policyFiles.filter(
          (f) => f !== state.files[action.index],
        ),
      };
    // One chip per Knowledge base: picking it again replaces the pick.
    case "attachKnowledge":
      return {
        ...state,
        knowledge: [
          ...state.knowledge.filter(
            (one) => one.selection.kb_id !== action.item.selection.kb_id,
          ),
          action.item,
        ],
      };
    case "unattachKnowledge":
      return {
        ...state,
        knowledge: state.knowledge.filter((_, i) => i !== action.index),
      };
    case "clear":
      return EMPTY_MESSAGE;
    default:
      return state;
  }
}
