import { useGetGraphVersions } from "src/api/agent-playground/agent-playground";
import { VERSION_STATUS } from "../utils/constants";

export default function useRecoveryVersion(graphId, failedVersionId, enabled) {
  const { data } = useGetGraphVersions(graphId, {
    enabled: enabled && !!graphId,
    meta: { errorHandled: true },
  });
  if (!enabled) return null;

  const versions = (data?.pages ?? []).flatMap(
    (page) => page.data?.result?.versions ?? [],
  );
  const active = versions.find((v) => v.status === VERSION_STATUS.ACTIVE);
  const target = [active, versions[0]].find(
    (v) => v && v.id !== failedVersionId,
  );
  if (!target) return null;

  return {
    id: target.id,
    label: target === active ? "Open active version" : "Open latest version",
  };
}
