import RuntimeTab from '../RuntimeTab';
import useRuntimeTabData from '../useRuntimeTabData';
import { SKILL } from './fixtures';

export default function RuntimeTabHarness(props) {
  const runtimeData = useRuntimeTabData(SKILL.id, { enabled: true });
  return <RuntimeTab {...props} skill={SKILL} runtimeData={runtimeData} />;
}
