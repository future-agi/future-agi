import { enqueueSnackbar } from "notistack";
import {
  buildSkillPlan,
  defaultSkillSelector,
  installerOptions,
} from "./install";
import { publicApiOrigin } from "./origin";

type Skill = {
  name: string;
  latestVersion: number | null;
  labels: { name: string }[];
};

type Access = {
  ready: boolean;
  scopeReady: boolean;
  canWrite: boolean;
  scope?: { organizationId: string; workspaceId: string };
};

export function installShortcut(skill: Skill, access: Access) {
  if (!access.scopeReady || !access.ready) {
    return { reason: "Checking workspace access…" };
  }
  if (!access.canWrite) {
    return { reason: "You need workspace member access to copy a plan." };
  }
  const selected = defaultSkillSelector(skill);
  if (!selected.label && !Number.isInteger(selected.version)) {
    return { reason: "Publish a version to copy an install command." };
  }
  const { origin } = publicApiOrigin();
  if (!origin) return { reason: "Ask an admin to set VITE_PUBLIC_API_ORIGIN." };

  try {
    const command = buildSkillPlan({
      ...installerOptions(undefined),
      label: selected.label,
      version: selected.version,
      name: skill.name,
      origin,
      organizationId: access.scope?.organizationId,
      workspaceId: access.scope?.workspaceId,
    });
    return { command };
  } catch (error) {
    return {
      reason:
        error instanceof Error
          ? error.message
          : "Unable to build the install plan.",
    };
  }
}

export async function copyInstallPlan(command?: string) {
  if (!command) return;
  try {
    await navigator.clipboard.writeText(command);
    enqueueSnackbar("Install command copied", { variant: "success" });
  } catch {
    enqueueSnackbar("Could not copy. Open Install to view the command.", {
      variant: "error",
    });
  }
}
