#!/usr/bin/env node
// Explains a failed `bin/e2e up` (Compose's --wait): which services are not
// healthy, which are, and for the code executor the host setting that keeps
// it unhealthy. Reads only: Compose ps rows on stdin and two kernel settings
// from /proc/sys/kernel. It never changes the host.
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const EXECUTOR = "code-executor";

// Rows of `docker compose ps --all --format
// '{{.Service}}\t{{.State}}\t{{.Health}}\t{{.ExitCode}}'`.
export function parsePs(text) {
  return text
    .split(/\r?\n/)
    .filter((line) => line.trim())
    .map((line) => {
      const [service = "", state = "", health = "", exitCode = ""] =
        line.split("\t");
      return {
        service: service.trim(),
        state: state.trim(),
        health: health.trim(),
        exitCode: exitCode.trim(),
      };
    })
    .filter((row) => row.service);
}

function readSetting(dir, name) {
  try {
    return readFileSync(path.join(dir, name), "utf8").trim();
  } catch {
    return undefined;
  }
}

// kernel.apparmor_restrict_unprivileged_userns (Ubuntu 23.10+) and
// kernel.unprivileged_userns_clone (Debian kernels); either may be absent.
export function readUsernsSettings(dir = "/proc/sys/kernel") {
  return {
    apparmorRestrict: readSetting(dir, "apparmor_restrict_unprivileged_userns"),
    usernsClone: readSetting(dir, "unprivileged_userns_clone"),
  };
}

function classify(row) {
  if (row.health === "healthy") return { ok: true, label: row.service };
  if (row.state === "running" && !row.health)
    return { ok: true, label: row.service };
  if (row.state === "exited" && row.exitCode === "0")
    return { ok: true, label: `${row.service} (completed)` };
  if (row.health) return { ok: false, label: `${row.service} (${row.health})` };
  if (row.state === "exited")
    return {
      ok: false,
      label: `${row.service} (exited with code ${row.exitCode || "?"})`,
    };
  return { ok: false, label: `${row.service} (${row.state || "unknown"})` };
}

function usernsBlocker({ apparmorRestrict, usernsClone } = {}) {
  if (apparmorRestrict === "1") {
    return "this host restricts unprivileged user namespaces (kernel.apparmor_restrict_unprivileged_userns=1, the default on Ubuntu 23.10 and later)";
  }
  if (usernsClone === "0") {
    return "this host does not allow unprivileged user namespaces (kernel.unprivileged_userns_clone=0)";
  }
  return undefined;
}

export function upDiagnosis({
  rows,
  services = [],
  userns = {},
  appUp = false,
  appUrl,
  apiUrl,
}) {
  const seen = new Set(rows.map((row) => row.service));
  const classified = [
    ...rows.map(classify),
    ...services
      .filter((service) => !seen.has(service))
      .map((service) => ({ ok: false, label: `${service} (not started)` })),
  ];
  const bad = classified.filter((entry) => !entry.ok);
  const good = classified.filter((entry) => entry.ok);
  const badNames = bad.map((entry) => entry.label.split(" ")[0]);
  const lines = [
    `bin/e2e up: ${bad.length || "some"} service${bad.length === 1 ? " is" : "s are"} not healthy.`,
  ];
  if (bad.length)
    lines.push(`  not healthy: ${bad.map((entry) => entry.label).join(", ")}`);
  if (good.length)
    lines.push(`  healthy: ${good.map((entry) => entry.label).join(", ")}`);
  const executorDown = badNames.includes(EXECUTOR);
  if (executorDown) {
    const blocker = usernsBlocker(userns);
    if (blocker) {
      lines.push(
        `${EXECUTOR}: ${blocker}. The code executor's nsjail needs unprivileged user namespaces to build each run's jail, so its health check fails.`,
      );
      lines.push(
        '  bin/e2e does not change host settings. INSTALLATION.md ("Code evals and the sandbox") explains the options; an administrator of this host decides.',
      );
    } else {
      lines.push(
        `${EXECUTOR}: no host setting that blocks user namespaces was found; its logs say why it is not healthy.`,
      );
    }
  }
  if (appUp) {
    const missing = executorDown
      ? "code evals and sandboxes will not run"
      : "flows that need the services above will fail";
    lines.push(
      `The app is up at ${appUrl} (api ${apiUrl}) and can be used, but ${missing} until ${badNames.join(", ") || "every service"} is healthy.`,
    );
  } else {
    lines.push(`The app is not answering at ${apiUrl}/health/.`);
  }
  for (const name of badNames) lines.push(`  logs: bin/e2e logs ${name}`);
  return lines;
}

function argValue(argv, name) {
  const i = argv.indexOf(name);
  return i >= 0 ? argv[i + 1] : undefined;
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  const argv = process.argv.slice(2);
  const rows = parsePs(readFileSync(0, "utf8"));
  const services = (argValue(argv, "--services") || "")
    .split(",")
    .filter(Boolean);
  const lines = upDiagnosis({
    rows,
    services,
    userns: readUsernsSettings(argValue(argv, "--kernel-dir")),
    appUp: argValue(argv, "--app-up") === "1",
    appUrl: argValue(argv, "--app-url"),
    apiUrl: argValue(argv, "--api-url"),
  });
  process.stdout.write(`${lines.join("\n")}\n`);
}
