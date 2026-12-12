import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parsePs, readUsernsSettings, upDiagnosis } from "./up-diagnosis.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const script = path.join(here, "up-diagnosis.mjs");

// `docker compose ps --all --format '{{.Service}}\t{{.State}}\t{{.Health}}\t{{.ExitCode}}'`
const standalonePs = [
  "app\trunning\thealthy\t0",
  "postgres\trunning\thealthy\t0",
  "clickhouse\trunning\thealthy\t0",
  "mock-llm\trunning\t\t0",
  "code-executor\trunning\tunhealthy\t0",
  "link-canary\trunning\thealthy\t0",
].join("\n");
const services = [
  "app",
  "postgres",
  "clickhouse",
  "mock-llm",
  "code-executor",
  "link-canary",
  "smtp-sink",
];
const urls = {
  appUrl: "http://localhost:3100",
  apiUrl: "http://localhost:8100",
};

function kernelDir(values) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "up-diagnosis-"));
  for (const [name, value] of Object.entries(values))
    writeFileSync(path.join(dir, name), `${value}\n`);
  return dir;
}

test("names the services that are not healthy apart from the healthy ones", () => {
  const text = upDiagnosis({
    rows: parsePs(standalonePs),
    services,
    userns: {},
    appUp: true,
    ...urls,
  }).join("\n");
  assert.match(
    text,
    /not healthy: code-executor \(unhealthy\), smtp-sink \(not started\)/,
  );
  assert.match(
    text,
    /healthy: app, postgres, clickhouse, mock-llm, link-canary/,
  );
  assert.match(text, /bin\/e2e logs code-executor/);
});

test("an unhealthy code executor on a host that restricts user namespaces names that setting", () => {
  const rows = parsePs(standalonePs);
  const text = upDiagnosis({
    rows,
    services: services.slice(0, 6),
    userns: { apparmorRestrict: "1" },
    appUp: true,
    ...urls,
  }).join("\n");
  assert.match(text, /kernel\.apparmor_restrict_unprivileged_userns=1/);
  assert.match(text, /nsjail/);
  assert.match(
    text,
    /The app is up at http:\/\/localhost:3100 \(api http:\/\/localhost:8100\)/,
  );
  assert.match(text, /code evals and sandboxes will not run/i);
  assert.match(text, /does not change host settings/);
  assert.doesNotMatch(text, /sudo|sysctl -w|apparmor_parser/);
});

test("a host with unprivileged_userns_clone=0 is named too", () => {
  const text = upDiagnosis({
    rows: parsePs(standalonePs),
    services,
    userns: { usernsClone: "0" },
    appUp: true,
    ...urls,
  }).join("\n");
  assert.match(text, /kernel\.unprivileged_userns_clone=0/);
  assert.doesNotMatch(text, /apparmor_restrict_unprivileged_userns=1/);
});

test("an unhealthy executor on an unrestricted host says no host cause was found", () => {
  const text = upDiagnosis({
    rows: parsePs(standalonePs),
    services,
    userns: { apparmorRestrict: "0", usernsClone: "1" },
    appUp: true,
    ...urls,
  }).join("\n");
  assert.match(text, /no host setting that blocks user namespaces was found/);
  assert.doesNotMatch(text, /apparmor_restrict_unprivileged_userns=1/);
});

test("says when the app itself is not answering", () => {
  const rows = parsePs(
    standalonePs.replace("app\trunning\thealthy", "app\trunning\tunhealthy"),
  );
  const text = upDiagnosis({
    rows,
    services,
    userns: { apparmorRestrict: "1" },
    appUp: false,
    ...urls,
  }).join("\n");
  assert.match(text, /not healthy: app \(unhealthy\)/);
  assert.match(
    text,
    /The app is not answering at http:\/\/localhost:8100\/health\//,
  );
  assert.doesNotMatch(text, /The app is up/);
});

test("completed one-shot jobs count as done; failed ones are named with their exit code", () => {
  const rows = parsePs(
    "migrate\texited\t\t0\nbootstrap\texited\t\t3\nbackend\trunning\thealthy\t0",
  );
  const text = upDiagnosis({
    rows,
    services: [],
    userns: {},
    appUp: false,
    ...urls,
  }).join("\n");
  assert.match(text, /not healthy: bootstrap \(exited with code 3\)/);
  assert.match(text, /healthy: migrate \(completed\), backend/);
});

test("reads both kernel settings read-only from the given directory", () => {
  const dir = kernelDir({ apparmor_restrict_unprivileged_userns: 1 });
  try {
    assert.deepEqual(readUsernsSettings(dir), {
      apparmorRestrict: "1",
      usernsClone: undefined,
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the command line prints the diagnosis from compose ps on stdin", () => {
  const dir = kernelDir({
    apparmor_restrict_unprivileged_userns: 1,
    unprivileged_userns_clone: 1,
  });
  try {
    const out = execFileSync(
      process.execPath,
      [
        script,
        "--app-url",
        urls.appUrl,
        "--api-url",
        urls.apiUrl,
        "--app-up",
        "1",
        "--services",
        services.slice(0, 6).join(","),
        "--kernel-dir",
        dir,
      ],
      { input: standalonePs, encoding: "utf8" },
    );
    assert.match(out, /not healthy: code-executor \(unhealthy\)/);
    assert.match(out, /kernel\.apparmor_restrict_unprivileged_userns=1/);
    assert.match(out, /The app is up at http:\/\/localhost:3100/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
