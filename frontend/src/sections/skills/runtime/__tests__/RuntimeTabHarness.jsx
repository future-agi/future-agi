import RuntimeTab from "../RuntimeTab";
import useRuntimeTabData from "../useRuntimeTabData";
import { SKILL } from "./fixtures";

// Test-only: the Runtime tab for the fixture skill, fed by the data hook the
// skill page owns, with the read switched on as when the tab is open.
export default function RuntimeTabHarness(props) {
  const data = useRuntimeTabData(SKILL.id, { enabled: true });
  return <RuntimeTab {...props} skill={SKILL} runtimeData={data} />;
}
