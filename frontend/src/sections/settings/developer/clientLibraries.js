/*
  Client libraries (T39): which of our clients this workspace calls, and what
  is retiring. Only the hand-written legacy Python client retires now.
  traceAI and ALK are out of scope and never shown as deprecated. Gateway
  SDKs follow the platform-SDK rule (plan T39): current, and any later
  retirement needs a migration guide and notice like any platform client.
  The 6 months' notice (stop date 15 Jun 2027) is a placeholder until it is
  confirmed. In the prototype the legacy row's state is a demo knob.
*/

export const STOP_DATE = "15 Jun 2027";
export const GUIDE_URL = "https://docs.futureagi.com/migrate/python-client";

/** The states a client in use can be in. `migrated` = no longer called. */
export const LEGACY_STATES = [
  { id: "deprecated", label: "Deprecated" },
  { id: "past", label: "Past date" },
  { id: "removed", label: "Removed" },
  { id: "migrated", label: "Migrated" },
];

/** Status text and tone by state: tone is a status colour key. */
export const STATUS_OF = {
  current: { label: "Current", tone: "success" },
  deprecated: { label: `Deprecated · stops ${STOP_DATE}`, tone: "warning" },
  past: { label: "No longer supported", tone: "danger" },
  removed: { label: "Removed", tone: "danger" },
  migrated: { label: "Migrated", tone: "success" },
  maintained: { label: "Maintained", tone: "neutral" },
};

export const clientRowsOf = (legacy) => [
  {
    id: "legacy",
    client: "Legacy Python client",
    pkg: "futureagi-legacy",
    version: legacy === "migrated" ? "—" : "0.9.4",
    status: legacy,
    seen: legacy === "migrated" ? "30+ days ago" : "2 hours ago",
    note:
      legacy === "removed"
        ? "Calls fail"
        : legacy === "past"
          ? "Calls still work"
          : null,
  },
  {
    id: "sdk",
    client: "Python SDK",
    pkg: "futureagi",
    version: "2.3.0",
    status: "current",
    seen: "5 minutes ago",
  },
  {
    id: "traceai",
    client: "traceAI",
    pkg: "traceai",
    version: "1.4.2",
    status: "maintained",
    seen: "1 hour ago",
  },
  {
    id: "alk",
    client: "Agent learning kit",
    pkg: "agent-learning-kit",
    version: "0.6.1",
    status: "maintained",
    seen: "Yesterday",
  },
  {
    id: "gateway",
    client: "Gateway SDKs",
    pkg: "futureagi-gateway",
    version: "1.1.0",
    status: "current",
    seen: "3 hours ago",
  },
];

/** The banner at the top of Developer. null when nothing needs doing. */
export const BANNER_OF = (legacy) =>
  ({
    deprecated: {
      tone: "warning",
      text: `Legacy Python client in use · fixes stop ${STOP_DATE}`,
    },
    past: {
      tone: "error",
      text: "Legacy Python client in use · past end of support",
    },
    removed: {
      tone: "error",
      text: "Legacy Python client in use · removed",
    },
  })[legacy] || null;

/** Old call → new call. */
export const CALL_CHANGES = [
  {
    what: "Create the client",
    old: "Client(api_key=KEY, secret_key=SECRET)",
    next: "FutureAGI()  # reads FI_API_KEY and FI_SECRET_KEY",
  },
  {
    what: "Run an eval",
    old: "client.evaluate(name, inputs)",
    next: "client.evals.run(name, inputs)",
  },
  {
    what: "Log a trace",
    old: "client.log_trace(trace)",
    next: "client.traces.log(trace)",
  },
  {
    what: "Read a dataset",
    old: "client.get_dataset(id)",
    next: "client.datasets.get(id)",
  },
  {
    what: "Import",
    old: "from futureagi import Client",
    next: "from fi import FutureAGI",
  },
];

export const IMPORT_WARNING = `futureagi-legacy is deprecated · fixes stop ${STOP_DATE} · ${GUIDE_URL}`;

export const CODEMOD_CMD = `# Commit first, then review with git diff
fi codemod legacy-python --path . --dry-run
fi codemod legacy-python --path . --write`;

export const CHECK_CMD = "fi doctor --clients";

export const CHECK_OUTPUT = `Clients found in this repo
  futureagi-legacy 0.9.4   deprecated · stops ${STOP_DATE}
  futureagi 2.3.0          current
Compatibility: 41 of 41 calls map to the new client. Nothing needs a manual change.`;

export const PIN_CMD = 'pip install "futureagi-legacy==0.9.4"';
