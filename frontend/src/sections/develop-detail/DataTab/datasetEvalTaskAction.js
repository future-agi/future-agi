// `Run eval task ▾` in the dataset toolbar, beside `Run prompt`. It used to
// sit alone in a bar of its own under the toolbar; as an ActionBar menu
// action it shares the toolbar's row, `More ▾` folding and ⌘K. It is the
// toolbar's one filled (primary) button: evaluating the rows is what this
// page is for, so Add rows and Run prompt stay quiet text actions.

export const EVAL_TASK_INTENT = {
  NEW: "new",
  ATTACH: "attach",
};

/**
 * @param {{onNew: () => void, onAttach: () => void, disabled?: boolean,
 *   reason?: string}} opts  `disabled`/`reason` follow Run prompt's rule
 *   (view-only, older version, processing, no rows, no Run access); the
 *   menu rows carry them too, so ⌘K and the menu agree with the button.
 * @returns the ActionBar action: the bar's primary (filled, never folds)
 */
export const runEvalTaskAction = ({
  onNew,
  onAttach,
  disabled = false,
  reason,
}) => ({
  id: "run-eval-task",
  label: "Run eval task",
  icon: "solar:play-circle-linear",
  priority: 2,
  variant: "primary",
  keywords: ["eval task", "evaluate dataset", "attach task"],
  disabled: Boolean(disabled),
  reason: disabled ? reason || undefined : undefined,
  menu: [
    {
      id: EVAL_TASK_INTENT.NEW,
      label: "New eval task for this dataset",
      icon: "solar:add-circle-linear",
      disabled: Boolean(disabled),
      reason: disabled ? reason || undefined : undefined,
      run: () => onNew(),
    },
    {
      id: EVAL_TASK_INTENT.ATTACH,
      label: "Attach & run existing task",
      icon: "solar:link-linear",
      disabled: Boolean(disabled),
      reason: disabled ? reason || undefined : undefined,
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
