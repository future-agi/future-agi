import EmptyState from "../../../components/EmptyState";
import { SCENARIOS_COPY } from "../scenarios.constants";
import AddScenariosButton from "./AddScenariosButton";

interface ScenariosEmptyStateProps {
  onAdd: () => void;
  lockReason?: string | null;
}

// Shown when the environment has no scenarios at all: rare, since they are
// normally derived when the environment is built.
export default function ScenariosEmptyState({
  onAdd,
  lockReason,
}: ScenariosEmptyStateProps) {
  return (
    <EmptyState
      icon="solar:widget-add-linear"
      title={SCENARIOS_COPY.emptyTitle}
      body={SCENARIOS_COPY.emptyBody}
      action={<AddScenariosButton onClick={onAdd} lockReason={lockReason} />}
    />
  );
}
