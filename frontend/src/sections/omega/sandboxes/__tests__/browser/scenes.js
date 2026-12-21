// The scenes the browser harness renders: what EE answers for each, in its
// omega-workspace-sandboxes/v1 shape. `data(CAPS_V2)` returns `{ caps,
// settings?, settingsError? }` for a 200 (`settingsError`: the settings read
// is refused, so the page can't name the items), or `{ error }` for an error
// answer. `replies` can script a sequence per endpoint (`list`, `settings`,
// `get:<id>`, `create`, `saveSettings`): each entry has `data` or `error` and
// optional `delayMs`. The last entry repeats. `page` is "list", "settings",
// "detail" or "drawer" (the create drawer
// rendered open on its own: the list never opens it while creation is
// blocked, New sandbox is off then). `role` is "admin" (an org Owner, the
// default) or "member".

const OFF_REASON = "Sandboxes are not enabled on this deployment.";

const off = (caps, { canEdit = true, reason = OFF_REASON } = {}) => ({
  caps: {
    ...caps,
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: "sandboxes_unavailable",
      reason,
    },
  },
});

/** Large refused by the host, XL by the ceiling: Small and Medium can run. */
const colimaSizes = (caps) =>
  caps.sizes.map((size) =>
    size.id === "large"
      ? {
          ...size,
          available: false,
          refusedBy: "host",
          reason:
            "The container host has 3.8 GB of memory; this size needs 4 GB.",
        }
      : size.id === "xl"
        ? {
            ...size,
            refusedBy: "ceiling",
            reason: "Above this deployment's sandbox limit (2 CPUs, 4 GB).",
          }
        : size,
  );

const noSizes = (caps) =>
  caps.sizes.map((size) => ({
    ...size,
    available: false,
    refusedBy: "host",
    reason: "The container host is too small.",
  }));

const noTemplates = (caps) =>
  caps.templates.map((template) => ({
    ...template,
    available: false,
    refusedBy: "host",
    reason: "This template's image is not on the container host yet.",
  }));

const STORED_SIZES_REASON =
  "This workspace offers only Large and XL, and none of them can run here. A workspace owner or admin can offer Small and Medium in the workspace's sandbox settings.";
const STORED_TEMPLATES_REASON =
  "This workspace offers only Omega agent, and it can't run here. A workspace owner or admin can offer another template in the workspace's sandbox settings.";

const refused = (caps, field, extra, reason, { canEdit = true } = {}) => ({
  ...caps,
  settings: { canEdit },
  createRefusal: { field, code: "sandboxes_unavailable", reason },
  ...extra,
});

/** A member's settings read: refused, as EE answers a member. */
const SETTINGS_FORBIDDEN = { state: "refused", status: 403, code: "forbidden" };

/** Omega agent refused by the host, with a reason a customer may read. */
const agentTooBig = (caps) =>
  caps.templates.map((template) =>
    template.id === "omega-agent"
      ? {
          ...template,
          available: false,
          refusedBy: "host",
          reason: "Its image is larger than this deployment allows.",
        }
      : template,
  );

/** The only template, Python data, turned off on this deployment. */
const onlyPythonOff = (caps) =>
  caps.templates
    .filter((template) => template.id === "python-data")
    .map((template) => ({
      ...template,
      available: false,
      refusedBy: "operator",
      reason: "An operator has not offered this template.",
    }));

const UPGRADE_REASON =
  "Sandboxes are turned off on this deployment during an upgrade.";

const olderService = () => ({
  error: {
    state: "unavailable",
    status: 503,
    code: "sandboxes_unavailable",
    message: "Service unavailable.",
  },
});

// The list says the same sandbox is active, but its own GET confirms off.
export const DETAIL_LIST_NAME = "Harness list-only sandbox";
const detailOff = (recordId, role = "admin") => ({
  page: "detail",
  recordId,
  role,
  data: (caps, viewerRole) => ({
    caps: { ...caps, settings: { canEdit: viewerRole !== "member" } },
    rows: [{ id: recordId, name: DETAIL_LIST_NAME, state: "active" }],
    replies: {
      [`get:${recordId}`]: [
        {
          error: {
            state: "error",
            status: 409,
            code: "sandboxes_unavailable",
            message: OFF_REASON,
          },
        },
      ],
    },
  }),
});

export const SCENES = {
  // The list with no sandbox host (no reason): Set up a sandbox host, Check again.
  s2a: { page: "list", data: (caps) => off(caps, { reason: null }) },
  // The list when the deployment gave a reason that is not a missing host.
  s1b: { page: "list", data: (caps) => off(caps, { reason: UPGRADE_REASON }) },
  // The same, as a member: Copy request and Learn more.
  s1bm: {
    page: "list",
    role: "member",
    data: (caps) => off(caps, { canEdit: false, reason: UPGRADE_REASON }),
  },
  // The list with EE's default reason, which only says no host is set up.
  s1h: {
    page: "list",
    data: (caps, role) => off(caps, { canEdit: role !== "member" }),
  },
  // Older service, generic 503: diagnostic for admins; request for members.
  s9a: { page: "list", data: olderService },
  s9b: { page: "settings", data: olderService },
  s9w: { page: "list", role: "workspace-admin", data: olderService },
  s9e: { page: "list", edition: "ee", data: olderService },
  s9m: { page: "list", role: "member", data: olderService },
  // A sandbox's own page while Sandboxes are off: admin and member.
  s6a: detailOff("sbx_harness_admin"),
  s6m: detailOff("sbx_harness_member", "member"),
  s3m: {
    page: "list",
    role: "member",
    data: (caps) => off(caps, { canEdit: false, reason: null }),
  },
  // Admin sees Settings off (no host). A member is denied even when the
  // workspace has a fitting pair (Small/Base); Medium also fits Base but
  // the workspace explicitly excludes it.
  s1s: {
    page: "settings",
    data: (caps, role) =>
      role === "member"
        ? {
            caps: {
              ...caps,
              settings: { canEdit: false },
              sizes: caps.sizes.map((size) =>
                size.id === "medium"
                  ? { ...size, available: false, refusedBy: "workspace" }
                  : size,
              ),
            },
            settingsError: SETTINGS_FORBIDDEN,
          }
        : off(caps, { reason: null }),
  },
  // Settings: stored sizes Large and XL can't run; Small and Medium can.
  s7b: {
    page: "settings",
    data: (caps) => ({
      caps: refused(
        caps,
        "size",
        { sizes: colimaSizes(caps) },
        STORED_SIZES_REASON,
      ),
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    }),
  },
  // The list with the same stored sizes.
  s7l: {
    page: "list",
    data: (caps) => ({
      caps: refused(
        caps,
        "size",
        { sizes: colimaSizes(caps) },
        STORED_SIZES_REASON,
      ),
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    }),
  },
  // Settings: no size can run at all.
  s7e: {
    page: "settings",
    data: (caps) => ({
      caps: refused(
        caps,
        "size",
        { sizes: noSizes(caps) },
        STORED_SIZES_REASON,
      ),
    }),
  },
  // The list: no size can run, nothing stored, so nothing can be named:
  // "No offered size can run on this deployment", Learn more, Check again.
  s7d: {
    page: "list",
    data: (caps) => ({
      caps: refused(caps, "size", { sizes: noSizes(caps) }, "No size can run."),
    }),
  },
  // The same on the list as a member, whose settings read is refused: only
  // the person who runs the deployment can change it, so Copy request.
  s7g: {
    page: "list",
    role: "member",
    data: (caps) => ({
      caps: refused(
        caps,
        "size",
        { sizes: noSizes(caps) },
        "No size can run.",
        { canEdit: false },
      ),
      settingsError: SETTINGS_FORBIDDEN,
    }),
  },
  // The create drawer opened on that state (compact, title in m1).
  s7c: {
    page: "drawer",
    data: (caps) => ({
      caps: refused(caps, "size", { sizes: noSizes(caps) }, "No size can run."),
    }),
  },
  // Phase 0 starts with an admitted pair and a genuinely scrolling list. The
  // two active rows leave room under the cap; hibernated rows fill the page.
  "s7c-valid-open": {
    page: "list",
    shell: "dashboard",
    data: (caps) => ({
      caps,
      rows: Array.from({ length: 32 }, (_, index) => ({
        id: `sbx_harness_row_${index}`,
        name: `Harness sandbox ${index + 1}`,
        state: index < 2 ? "active" : "hibernated",
      })),
    }),
  },
  // Settings: stored Omega agent can't run, with its own reason line.
  s8a: {
    page: "settings",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: agentTooBig(caps) },
        STORED_TEMPLATES_REASON,
      ),
      settings: { templates: ["base", "omega-agent"] },
    }),
  },
  // The list: no template can run, nothing to name.
  s8d: {
    page: "list",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: noTemplates(caps) },
        "No template can run.",
      ),
    }),
  },
  // The same as a member whose settings read is refused: the same title.
  s8g: {
    page: "list",
    role: "member",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: noTemplates(caps) },
        "No template can run.",
        { canEdit: false },
      ),
      settingsError: SETTINGS_FORBIDDEN,
    }),
  },
  // The create drawer opened on the template state.
  s8c: {
    page: "drawer",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: noTemplates(caps) },
        "No template can run.",
      ),
    }),
  },
  // Settings: the stored template Omega agent can't run; Base can.
  s8b: {
    page: "settings",
    data: (caps) => ({
      caps: refused(caps, "template", {}, STORED_TEMPLATES_REASON),
      settings: { templates: ["base", "omega-agent"] },
    }),
  },
  // Settings: no template can run at all.
  s8e: {
    page: "settings",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: noTemplates(caps) },
        "No template can run.",
      ),
    }),
  },
  // Settings: the only template, Python data, is turned off on this
  // deployment by whoever runs it: restricted, and a request to send them.
  s8h: {
    page: "settings",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: onlyPythonOff(caps) },
        "No template can run.",
      ),
      settings: { templates: ["python-data"] },
    }),
  },
  // The same on the list, as an admin.
  s8i: {
    page: "list",
    data: (caps) => ({
      caps: refused(
        caps,
        "template",
        { templates: onlyPythonOff(caps) },
        "No template can run.",
      ),
      settings: { templates: ["python-data"] },
    }),
  },
};

// 2A-only scenarios are invisible to the legacy/default walks.
export const at2A = (scene, caps, role, params) => {
  const canEdit = role !== "member";
  const rows = params.has("nonempty")
    ? [{ id: "sbx_gate_row", name: "Harness sandbox", state: "active" }]
    : [];
  const initial =
    scene === "s1-neutral"
      ? {
          wire: {
            status: 409,
            reason: "Sandboxes are paused for this region.",
          },
        }
      : SCENES[scene].data(caps, role);
  const raw = params.get("wire");
  const wire = raw ? JSON.parse(raw) : initial.wire;
  const roleCaps = (value) => ({
    ...value,
    settings: { ...value.settings, canEdit },
  });
  const list = (value) => ({
    schemaVersion: "omega-workspace-sandboxes/v1",
    sandboxes: [],
    ...value,
  });
  const host = list(off(caps, { canEdit, reason: null }));
  // Failed HTTP reads have no typed rows or capability bits. Model an older
  // 200 retained by the scoped query instead of attaching those to the error.
  const previousList =
    ((wire && rows.length > 0) || params.has("heldAuthority")) &&
    list({ caps: { settings: { canEdit }, sizes: [], templates: [] } });
  const c4 = {
    caps: refused(caps, "size", {
      defaultSize: "large",
      sizes: colimaSizes(caps)
        .filter(({ id }) => ["small", "large"].includes(id))
        .map((size) =>
          size.id === "small"
            ? {
                ...size,
                available: false,
                refusedBy: canEdit ? "workspace" : "host",
              }
            : size,
        ),
    }),
    settings: { sizes: ["large"], defaultSize: "large" },
  };
  const reply = params.get("next");
  const transition = {
    // A real catalog is present, but neither a valid pair nor an extra
    // image exists. The scoped list can open without admitting creation.
    ready: {
      data: list({ caps: { settings: { canEdit }, sizes: [], templates: [] } }),
    },
    upgrade: { data: list(off(caps, { canEdit, reason: UPGRADE_REASON })) },
    maintenance: {
      data: list(
        off(caps, { canEdit, reason: "Sandboxes are paused for maintenance." }),
      ),
    },
    c4: { data: list({ caps: roleCaps(c4.caps) }) },
    service: olderService(),
  }[reply];
  return {
    ...initial,
    ...(initial.caps && { caps: roleCaps(initial.caps) }),
    rows,
    ...(wire && { wire }),
    ...(previousList && { previousList }),
    ...(role === "member" && { settingsError: SETTINGS_FORBIDDEN }),
    ...(reply === "c4" && {
      repairSettings: {
        caps: roleCaps(c4.caps),
        settings: c4.settings,
        canEdit,
      },
    }),
    transition: transition ?? { data: host },
  };
};
