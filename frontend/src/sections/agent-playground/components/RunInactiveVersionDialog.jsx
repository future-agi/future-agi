import React from "react";
import {
  useAgentPlaygroundStoreShallow,
  useWorkflowRunStoreShallow,
} from "../store";
import useWorkflowExecution from "../hooks/useWorkflowExecution";
import ConfirmationDialog from "./ConfirmationDialog";

// An agent run always uses the active version, so running an inactive one
// makes it active. That undoes a rollback, so it is never done without asking.
export default function RunInactiveVersionDialog() {
  const { open, setOpen } = useWorkflowRunStoreShallow((s) => ({
    open: s.runInactiveDialogOpen,
    setOpen: s.setRunInactiveDialogOpen,
  }));
  const { versionName } = useAgentPlaygroundStoreShallow((s) => ({
    versionName: s.currentAgent?.version_name,
  }));
  const { runWorkflow } = useWorkflowExecution();
  const name = versionName || "This version";

  return (
    <ConfirmationDialog
      open={open}
      onClose={() => setOpen(false)}
      onConfirm={() => {
        setOpen(false);
        runWorkflow({ activateInactive: true });
      }}
      title={`Make ${versionName || "this version"} active and run it?`}
      message={`${name} is inactive. Runs always use the active version, so running it makes it active in place of the version that is active now.`}
      confirmText="Make active and run"
      cancelText="Cancel"
      confirmColor="primary"
    />
  );
}
