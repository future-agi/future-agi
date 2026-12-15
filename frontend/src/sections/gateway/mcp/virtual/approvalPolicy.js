export function approvalForm(policy) {
  return {
    require: policy?.require || "none",
    tools: (policy?.tools || []).join("\n"),
    validity: policy?.validity || "once",
    ttl: String(policy?.ttl_seconds ?? 300),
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

function matchesPattern(pattern, name) {
  if (!pattern || !name) return false;
  if (pattern === name) return true;
  if (pattern.endsWith("/*")) {
    return name.startsWith(pattern.slice(0, -1));
  }
  return false;
}

/**
 * Mirrors gateway approval_bindings.go effective approval decision so the UI
 * previews accurately before save. Upstream readOnlyHint annotations are only
 * trusted when serverTrustedAnnotations is true.
 */
export function classifyToolApproval({
  policy,
  tool,
  serverTrustedAnnotations = false,
}) {
  const requireMode = policy?.require || "none";
  if (requireMode === "none") {
    return {
      requiresApproval: false,
      classification: "read",
      label: "No approval",
      reason: "Approvals are disabled for this virtual server.",
    };
  }

  if (requireMode === "listed") {
    const patterns = Array.isArray(policy?.tools) ? policy.tools : [];
    const toolNames = [tool?.fullName, tool?.name].filter(Boolean);
    const matched = patterns.some((pat) =>
      toolNames.some((n) => matchesPattern(pat, n)),
    );
    return matched
      ? {
          requiresApproval: true,
          classification: "listed",
          label: "Needs approval",
          reason: "Matches the selected approval tool patterns.",
        }
      : {
          requiresApproval: false,
          classification: "read",
          label: "No approval",
          reason: "Not matched by the selected approval tool patterns.",
        };
  }

  const annotations = tool?.annotations || {};
  const isDestructive = annotations.destructiveHint === true;
  const isReadOnly = annotations.readOnlyHint === true;
  const explicitlyNonDestructive = annotations.destructiveHint === false;
  const trusted = Boolean(serverTrustedAnnotations);

  if (isDestructive) {
    return {
      requiresApproval: true,
      classification: "destructive",
      label: "Needs approval (destructive)",
      reason: "Marked destructiveHint=true.",
    };
  }

  if (!trusted) {
    if (isReadOnly) {
      return {
        requiresApproval: true,
        classification: "unreviewed_read",
        label: "Needs approval (unreviewed server)",
        reason:
          "Marked readOnlyHint=true, but this server does not have trusted annotations enabled.",
      };
    }
    return {
      requiresApproval: true,
      classification: requireMode === "write" ? "write" : "destructive",
      label: "Needs approval (unreviewed server)",
      reason: "Server annotations are not trusted.",
    };
  }

  if (isReadOnly) {
    return {
      requiresApproval: false,
      classification: "read",
      label: "Read-only (no approval)",
      reason: "Verified readOnlyHint=true on a trusted-annotations server.",
    };
  }

  if (requireMode === "write") {
    return {
      requiresApproval: true,
      classification: "write",
      label: "Needs approval (write)",
      reason: "Non-read-only tools require approval under the write policy.",
    };
  }

  if (requireMode === "destructive") {
    if (explicitlyNonDestructive) {
      return {
        requiresApproval: false,
        classification: "write",
        label: "No approval",
        reason: "Marked destructiveHint=false on a trusted-annotations server.",
      };
    }
    return {
      requiresApproval: true,
      classification: "destructive",
      label: "Needs approval (destructive default)",
      reason:
        "Missing destructiveHint defaults to destructive until explicitly declared false.",
    };
  }

  return {
    requiresApproval: true,
    classification: "write",
    label: "Needs approval",
    reason: "Unsupported approval mode.",
  };
}
