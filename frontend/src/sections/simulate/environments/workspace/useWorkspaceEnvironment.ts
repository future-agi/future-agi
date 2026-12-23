import { useEnvironment } from "src/api/simulate-environments/environment";
import useDesignEnvironment from "../design/useDesignEnvironment";
import { useEnvironmentsStore } from "../store/useEnvironmentsStore";

interface ClientEnvironments {
  workspaceEnvs: Record<string, object | undefined>;
}

/** The environment an id opens, with the records only this browser holds. */
export default function useWorkspaceEnvironment(envId: string) {
  const clientEnv = useEnvironmentsStore(
    (s: ClientEnvironments) => s.workspaceEnvs[envId],
  );
  const designEnv = useDesignEnvironment(envId);
  return useEnvironment(envId, { clientEnv, designEnv });
}
