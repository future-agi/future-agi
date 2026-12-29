// Pure helpers for the schedule form: the API shape in and out.
export const EDIT_ROLES = ["Owner", "Admin", "workspace_admin"];

export const canEditSchedule = ({ role, user }) =>
  EDIT_ROLES.includes(user?.organization_role) || EDIT_ROLES.includes(role);

export const toForm = (r) => ({
  frequency: r?.frequency ?? "off",
  time: r?.time ?? "09:00",
  weekday: r?.weekday ?? 0,
  timezone: r?.timezone ?? "UTC",
  threshold: String(r?.threshold ?? 0),
  emails: (r?.notification_emails ?? []).join(", "),
  webhook: r?.webhook_url ?? "",
});

export const parseEmails = (text) =>
  String(text ?? "")
    .split(/[,\s;]+/)
    .map((e) => e.trim())
    .filter(Boolean);

export const toBody = (f) => ({
  frequency: f.frequency,
  time: f.time,
  weekday: Number(f.weekday),
  timezone: f.timezone,
  threshold: Math.max(0, parseInt(f.threshold, 10) || 0),
  notification_emails: parseEmails(f.emails),
  webhook_url: f.webhook.trim() || null,
});
