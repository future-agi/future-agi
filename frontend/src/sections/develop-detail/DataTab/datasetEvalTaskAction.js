// `Run eval task ▾` in the dataset toolbar, beside `Run prompt`. It used to
// sit alone in a bar of its own under the toolbar; as an ActionBar menu
// action it shares the toolbar's row, style, `More ▾` folding and ⌘K.

export const EVAL_TASK_INTENT = {
  NEW: "new",
  ATTACH: "attach",
};

/**
 * @param {{onNew: () => void, onAttach: () => void}} handlers
 * @returns the ActionBar action (priority 2, like Run prompt)
 */
export const runEvalTaskAction = ({ onNew, onAttach }) => ({
  id: "run-eval-task",
  label: "Run eval task",
  icon: "solar:play-circle-linear",
  priority: 2,
  keywords: ["eval task", "evaluate dataset", "attach task"],
  menu: [
    {
      id: EVAL_TASK_INTENT.NEW,
      label: "New eval task for this dataset",
      run: () => onNew(),
    },
    {
      id: EVAL_TASK_INTENT.ATTACH,
      label: "Attach & run existing task",
      run: () => onAttach(),
    },
  ],
});

/** Puts `action` right after Run prompt, or last when Run prompt is absent. */
export const insertAfterRunPrompt = (actions, action) => {
  const at = actions.findIndex((a) => a.id === "run-prompt");
  const next = [...actions];
  next.splice(at === -1 ? next.length : at + 1, 0, action);
  return next;
};
