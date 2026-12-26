import { globMatch } from "./virtualServers";

export function approvalForm(policy) {
  return {
    require: policy?.require || "none",
    tools: (policy?.tools || []).join("\n"),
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
  const tools = [
    ...new Set(
      form.tools
        .split("\n")
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  ];
  if (
    form.require === "listed" &&
    (!tools.length || tools.some((s) => !s.includes("/")))
  ) {
    throw new Error("Add at least one server/tool pattern, one per line.");
  }
  return {
    require: form.require,
    tools,
    validity: form.validity,
    ttl_seconds: Number(form.ttl),
  };
}

// The gateway's approval decision for one tool (approval_bindings.go,
// approvalRequired), so the drawer can show it before save. A tool's
// readOnlyHint and destructiveHint=false count only when its server is
// marked trusted_annotations; on any other server every tool waits for
// approval under "write" and "destructive", read-only tools included.
// tool: { names, annotations }, where names are the names a "listed"
// pattern may match.
export function classifyToolApproval({ policy, tool, serverTrusted = false }) {
  const require = policy?.require || "none";
  if (require === "none") {
    return { requiresApproval: false, kind: "none", label: "No approval" };
  }
  if (require === "listed") {
    const patterns = Array.isArray(policy?.tools) ? policy.tools : [];
    const names = (tool?.names || []).filter(Boolean);
    const listed = patterns.some((pattern) =>
      names.some((name) => globMatch(pattern, name)),
    );
    return listed
      ? { requiresApproval: true, kind: "listed", label: "Needs approval" }
      : { requiresApproval: false, kind: "none", label: "No approval" };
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
