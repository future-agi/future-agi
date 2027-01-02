import { globMatch } from "./virtualServers";

// The tools a rule holds by name. Beside "write" and "destructive" they have a
// field of their own: the gateway ignores a tools list that was left there.
// The settings API takes and stores that field in two spellings.
const alsoTools = (policy) => policy?.also_tools ?? policy?.alsoTools;
export const heldByName = (policy) =>
  (policy?.require === "listed" ? policy.tools : alsoTools(policy)) || [];

const patternsOf = (text) => [
  ...new Set(
    text
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean),
  ),
];

export function approvalForm(policy) {
  return {
    require: policy?.require || "none",
    tools: (policy?.tools || []).join("\n"),
    alsoTools: (alsoTools(policy) || []).join("\n"),
    alsoStored: Boolean(alsoTools(policy)?.length),
    validity: policy?.validity || "once",
    // The gateway's own expiry for a policy saved without one
    // (agentcc-gateway internal/tenant/config_mcp.go).
    ttl: String(policy?.ttl_seconds ?? 900),
  };
}

export function approvalPatch(form) {
  if (!["none", "listed", "write", "destructive"].includes(form.require)) {
    throw new Error("Choose when approval is required.");
  }
  if (form.require === "none") return { require: "none" };
  if (!["once", "ttl"].includes(form.validity)) {
    throw new Error("Choose once-only or reusable approval validity.");
  }
  if (
    !/^\d+$/.test(form.ttl) ||
    Number(form.ttl) < 1 ||
    Number(form.ttl) > 86400
  ) {
    throw new Error("Expiry must be a whole number from 1 to 86400 seconds.");
  }
  const listed = form.require === "listed";
  const names = patternsOf((listed ? form.tools : form.alsoTools) || "");
  // A save of a bundle writes some names as server__tool.
  if ((listed && !names.length) || names.some((s) => !/\/|__/.test(s))) {
    throw new Error(
      listed
        ? "Add at least one server/tool pattern, one per line."
        : "Write each of these tools as server/tool, one per line.",
    );
  }
  // Only with something in it, or to empty a stored one: an older gateway refuses
  // a configuration with a field it does not know.
  const also =
    names.length || form.alsoStored ? { also_tools: names } : undefined;
  return {
    require: form.require,
    ...(listed ? { tools: names } : also),
    validity: form.validity,
    ttl_seconds: Number(form.ttl),
  };
}

// The gateway's approval decision for one tool (approval_bindings.go,
// approvalRequired), so the drawer can show it before save. A tool's
// readOnlyHint and destructiveHint=false count only when its server is
// marked trusted_annotations; on any other server every tool waits for
// approval under "write" and "destructive", read-only tools included.
// The tools a rule holds by name wait under every rule (heldByName).
// tool: { names, annotations }, where names are the names a pattern of the
// list may match.
export function classifyToolApproval({ policy, tool, serverTrusted = false }) {
  const require = policy?.require || "none";
  if (require === "none") {
    return { requiresApproval: false, kind: "none", label: "No approval" };
  }
  const patterns = heldByName(policy);
  const names = (tool?.names || []).filter(Boolean);
  if (
    patterns.some((pattern) => names.some((name) => globMatch(pattern, name)))
  ) {
    return { requiresApproval: true, kind: "listed", label: "Needs approval" };
  }
  if (require === "listed") {
    return { requiresApproval: false, kind: "none", label: "No approval" };
  }
  if (require !== "write" && require !== "destructive") {
    return {
      requiresApproval: true,
      kind: "unknown",
      label: "Needs approval (unknown policy)",
    };
  }
  const hints =
    tool?.annotations && typeof tool.annotations === "object"
      ? tool.annotations
      : {};
  if (hints.destructiveHint === true) {
    return {
      requiresApproval: true,
      kind: "destructive",
      label: "Needs approval (destructive)",
    };
  }
  if (serverTrusted !== true) {
    const readOnly = hints.readOnlyHint === true;
    return {
      requiresApproval: true,
      kind: readOnly ? "unreviewed-read" : "unreviewed",
      label: readOnly
        ? "Needs approval (read-only, unreviewed server)"
        : "Needs approval (unreviewed server)",
    };
  }
  if (hints.readOnlyHint === true) {
    return {
      requiresApproval: false,
      kind: "read",
      label: "No approval (read-only)",
    };
  }
  if (require === "write") {
    return {
      requiresApproval: true,
      kind: "write",
      label: "Needs approval (write)",
    };
  }
  if (hints.destructiveHint === false) {
    return {
      requiresApproval: false,
      kind: "write",
      label: "No approval (not destructive)",
    };
  }
  return {
    requiresApproval: true,
    kind: "destructive",
    label: "Needs approval (no destructive hint)",
  };
}
