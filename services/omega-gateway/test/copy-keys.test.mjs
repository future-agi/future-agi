// scripts/copy-keys.mjs, which the omega-keys-init service of the self-host overlays runs: what it
// gives each service, and that a file or a setting it cannot use leaves every volume empty.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { readSigningKey } from "../src/manifest-source.mjs";

const SCRIPT = fileURLToPath(
  new URL("../scripts/copy-keys.mjs", import.meta.url),
);
const SECRET = "synthetic-host-events-secret-0123456789";

const pair = () => crypto.generateKeyPairSync("rsa", { modulusLength: 2048 });
const { privateKey, publicKey } = pair();
const pem = privateKey.export({ type: "pkcs8", format: "pem" });
const { dp, dq, qi } = privateKey.export({ format: "jwk" });
const jwk = (key, kid) => ({ ...key.export({ format: "jwk" }), kid });
const secrets = (...keys) => ({
  schemaVersion: "omega-host-events-secrets/v1",
  keys: keys.map(([keyId, secret]) => ({ keyId, secret })),
});

/** Runs the script on made-up files; `inputs` and `env` change a set that works. */
function copy(t, { inputs = {}, env = {}, volumes } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "omega-copy-keys-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const out = volumes ?? path.join(root, "out");
  for (const name of ["gateway", "omega-ee", "app"])
    fs.mkdirSync(path.join(out, name), { recursive: true });
  const files = {
    "host-events-secrets.json": secrets(["selfhost-1", SECRET]),
    "jwks.json": { keys: [jwk(publicKey, "selfhost-1")] },
    "issuer.pem": pem,
    ...inputs,
  };
  fs.mkdirSync(path.join(root, "in"));
  for (const [name, content] of Object.entries(files)) {
    const file = path.join(root, "in", name);
    if (content === "folder") fs.mkdirSync(file);
    else if (content === "unset") fs.symlinkSync("/dev/null", file);
    else
      fs.writeFileSync(
        file,
        typeof content === "string" ? content : JSON.stringify(content),
      );
  }
  const run = spawnSync(process.execPath, [SCRIPT], {
    encoding: "utf8",
    env: {
      PATH: process.env.PATH,
      KEYS_IN: path.join(root, "in"),
      KEYS_OUT: out,
      ISSUER: "https://localhost/omega",
      GATEWAY_KEY_ID: "selfhost-1",
      SIGNING_KEY_ID: "selfhost-1",
      APP_USER: "10001",
      ...env,
    },
  });
  const read = (volume) =>
    Object.fromEntries(
      fs
        .readdirSync(path.join(out, volume))
        .map((name) => [
          name,
          fs.readFileSync(path.join(out, volume, name), "utf8"),
        ]),
    );
  return {
    out,
    status: run.status,
    text: run.stdout + run.stderr,
    gateway: read("gateway"),
    ee: read("omega-ee"),
    app: read("app"),
  };
}

test("each service gets its own files, private to its user", (t) => {
  const result = copy(t);
  assert.equal(result.status, 0, result.text);
  assert.deepEqual(Object.keys(result.gateway).sort(), [
    "host-events-secrets.json",
    "jwks.json",
  ]);
  assert.deepEqual(Object.keys(result.ee).sort(), [
    "host-assertions.json",
    "host-events-secrets.json",
  ]);
  assert.equal(result.app["issuer.pem"], pem);
  assert.equal(result.app["host-events-secret"], SECRET);
  assert.deepEqual(JSON.parse(result.ee["host-assertions.json"]), {
    schemaVersion: "omega-host-assertions/v1",
    issuer: "https://localhost/omega",
    audience: "omega-squad",
    jwks: { keys: [jwk(publicKey, "selfhost-1")] },
    bindings: [],
    justInTime: true,
  });
  const mode = fs.statSync(path.join(result.out, "app", "issuer.pem")).mode;
  assert.equal(mode & 0o777, 0o400);
});

test("a secret with any character in it reaches Future AGI as the gateway reads it", (t) => {
  for (const secret of [
    `{"braces": and quotes}, 0123456789 0123456789`,
    "back\\slash \\n \\u0041 0123456789 0123456789",
    "it's $HOME `id` ünïcode 0123456789 0123456789",
  ]) {
    const result = copy(t, {
      inputs: { "host-events-secrets.json": secrets(["selfhost-1", secret]) },
    });
    assert.equal(result.status, 0, result.text);
    assert.equal(result.app["host-events-secret"], secret);
    const { key } = readSigningKey(
      path.join(result.out, "gateway", "host-events-secrets.json"),
      "selfhost-1",
    );
    assert.equal(key.toString("utf8"), secret);
  }
});

test("a space around a secret keeps Omega running and is named", (t) => {
  for (const secret of [` ${SECRET}`, `${SECRET}\n`]) {
    const file = secrets(["selfhost-1", secret]);
    const result = copy(t, { inputs: { "host-events-secrets.json": file } });
    assert.equal(result.status, 0, result.text);
    assert.match(result.text, /OMEGA_HOST_EVENTS_SECRETS_FILE has a space/);
    assert.doesNotMatch(result.text, /synthetic/);
    const copied = path.join(result.out, "gateway", "host-events-secrets.json");
    const { key } = readSigningKey(copied, "selfhost-1");
    assert.equal(key.toString("utf8"), secret);
    assert.deepEqual(JSON.parse(result.ee["host-events-secrets.json"]), file);
    // Future AGI would sign with another secret than the one Omega EE checks.
    assert.equal("host-events-secret" in result.app, false);
    assert.equal(result.app["issuer.pem"], pem);
  }
});

test("a key is chosen by its whole name", (t) => {
  const keys = secrets(
    ["selfhost-10", `${SECRET}-ten`],
    ["old-selfhost-1", `${SECRET}-old`],
    ["selfhost-1", SECRET],
    ["selfhost-1.next", `${SECRET}-next`],
  );
  const inputs = { "host-events-secrets.json": keys };
  assert.equal(copy(t, { inputs }).app["host-events-secret"], SECRET);
  assert.equal(
    copy(t, { inputs, env: { GATEWAY_KEY_ID: "selfhost-10" } }).app[
      "host-events-secret"
    ],
    `${SECRET}-ten`,
  );
});

test("a wrong key name of Future AGI alone leaves Omega its keys", (t) => {
  const { out } = copy(t);
  const inputs = {
    "host-events-secrets.json": secrets(
      ["selfhost-1", SECRET],
      ["short", "too-short"],
    ),
  };
  for (const name of ["prod-1", "short"]) {
    const env = { APP_KEY_ID: name };
    const result = copy(t, { inputs, env, volumes: out });
    assert.equal(result.status, 0, result.text);
    // Without the line that says all is well: the installer repeats this one.
    assert.match(result.text, /\bOMEGA_HOST_EVENTS_KEY_ID\b.*Omega works/);
    assert.equal(result.text.trim().split("\n").length, 1);
    assert.equal("host-events-secret" in result.app, false);
    assert.equal(result.app["issuer.pem"], pem);
    assert.ok(result.gateway["jwks.json"] && result.ee["host-assertions.json"]);
  }
});

test("a container made before the setting was renamed keeps its keys", (t) => {
  const inputs = { "host-events-secrets.json": secrets(["prod-1", SECRET]) };
  const old = { GATEWAY_KEY_ID: undefined, KEY_ID: "prod-1" };
  const result = copy(t, { inputs, env: old });
  assert.equal(result.status, 0, result.text);
  assert.equal(result.app["host-events-secret"], SECRET);
  assert.ok(result.gateway["jwks.json"] && result.ee["host-assertions.json"]);
});

test("only the public fields of a key are passed on", (t) => {
  const key = jwk(publicKey, "selfhost-1");
  const file = { keys: [{ ...key, note: SECRET }], note: SECRET };
  const result = copy(t, { inputs: { "jwks.json": file } });
  assert.equal(result.status, 0, result.text);
  assert.deepEqual(JSON.parse(result.gateway["jwks.json"]), { keys: [key] });
  assert.deepEqual(JSON.parse(result.ee["host-assertions.json"]).jwks, {
    keys: [key],
  });
});

test("a file another run is still writing is left to it", (t) => {
  const { out } = copy(t);
  const file = (name) => path.join(out, "gateway", name);
  fs.writeFileSync(file("jwks.json.other.new"), "");
  fs.writeFileSync(file("jwks.json.killed.new"), "");
  fs.utimesSync(file("jwks.json.killed.new"), 0, 0);
  const result = copy(t, { volumes: out });
  assert.equal(result.status, 0, result.text);
  assert.deepEqual(Object.keys(result.gateway).sort(), [
    "host-events-secrets.json",
    "jwks.json",
    "jwks.json.other.new",
  ]);
});

test("an issuer with a quote or an at sign is passed on as it is", (t) => {
  const issuer = "https://omega.example.com/o'neil@home";
  const result = copy(t, { env: { ISSUER: issuer } });
  assert.equal(result.status, 0, result.text);
  assert.equal(JSON.parse(result.ee["host-assertions.json"]).issuer, issuer);
});

test("what cannot work is named, without a part of a file, and leaves every volume empty", (t) => {
  const other = pair();
  const cases = [
    [
      "OMEGA_HOST_EVENTS_SECRETS_FILE",
      { inputs: { "host-events-secrets.json": "folder" } },
    ],
    [
      "OMEGA_HOST_EVENTS_SECRETS_FILE",
      { inputs: { "host-events-secrets.json": `{"${SECRET}` } },
    ],
    [
      "OMEGA_HOST_EVENTS_SECRETS_FILE",
      {
        inputs: {
          "host-events-secrets.json": secrets(
            ["selfhost-1", SECRET],
            ["selfhost-1", `${SECRET}-2`],
          ),
        },
      },
    ],
    [
      "OMEGA_HOST_EVENTS_SECRETS_FILE",
      {
        inputs: {
          "host-events-secrets.json": secrets(["selfhost-1", "too-short"]),
        },
      },
    ],
    [
      "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID",
      { inputs: { "host-events-secrets.json": secrets(["prod-1", SECRET]) } },
    ],
    ["OMEGA_ASSERTION_JWKS_FILE", { inputs: { "jwks.json": "folder" } }],
    ["OMEGA_ASSERTION_JWKS_FILE", { inputs: { "jwks.json": "not json" } }],
    ["OMEGA_ASSERTION_JWKS_FILE", { inputs: { "jwks.json": { keys: [] } } }],
    // Both halves in the public file, or a part of the private one anywhere in it.
    ...[
      { keys: [jwk(privateKey, "selfhost-1")] },
      { keys: [{ ...jwk(publicKey, "selfhost-1"), dp, dq, qi }] },
      { ...jwk(privateKey, "old"), keys: [jwk(publicKey, "selfhost-1")] },
    ].map((file) => [
      "OMEGA_ASSERTION_JWKS_FILE",
      { inputs: { "jwks.json": file } },
    ]),
    ["OMEGA_ISSUER_PRIVATE_KEY_PATH", { inputs: { "issuer.pem": "folder" } }],
    ["OMEGA_ISSUER_PRIVATE_KEY_PATH", { inputs: { "issuer.pem": "no key" } }],
    [
      "OMEGA_ISSUER_PRIVATE_KEY_PATH",
      {
        inputs: {
          "issuer.pem": other.privateKey.export({
            type: "pkcs8",
            format: "pem",
          }),
        },
      },
    ],
    [
      "OMEGA_SQUAD_DELEGATION_KEY_ID",
      { inputs: { "jwks.json": { keys: [jwk(publicKey, "prod-1")] } } },
    ],
    ["OMEGA_ASSERTION_ISSUER", { env: { ISSUER: "http://localhost/omega" } }],
    ["OMEGA_ASSERTION_ISSUER", { env: { ISSUER: "https://a@example.com" } }],
  ];
  for (const [setting, change] of cases) {
    // The volumes hold the keys of an earlier run.
    const { out } = copy(t);
    const result = copy(t, { ...change, volumes: out });
    const what = `${setting}: ${result.text}`;
    assert.equal(result.status, 1, what);
    assert.ok(result.text.includes(setting), what);
    assert.ok(!result.text.includes(SECRET), what);
    assert.equal(result.text.trim().split("\n").length, 1, what);
    assert.deepEqual([result.gateway, result.ee, result.app], [{}, {}, {}]);
  }
});

test("no message holds a name from a file or from .env", (t) => {
  // Names and secrets in each other's place.
  const own = crypto.randomBytes(32).toString("hex");
  const swapped = secrets([own, "selfhost-1"]);
  const file = (content) => ({ "host-events-secrets.json": content });
  const cases = [
    ["1 key,", { inputs: file(swapped) }],
    [
      "3 keys,",
      { inputs: file(secrets([own, "a"], ["prod-1", own], ["b", own])) },
    ],
    [
      "2 of the 2 keys",
      {
        inputs: file(secrets([own, own], [own, own])),
        env: { GATEWAY_KEY_ID: own },
      },
    ],
    ["32 bytes", { inputs: file(swapped), env: { GATEWAY_KEY_ID: own } }],
    ["OMEGA_GATEWAY_HOST_EVENTS_KEY_ID", { env: { GATEWAY_KEY_ID: own } }],
    ["OMEGA_SQUAD_DELEGATION_KEY_ID", { env: { SIGNING_KEY_ID: own } }],
    [
      "OMEGA_SQUAD_DELEGATION_KEY_ID",
      { inputs: { "jwks.json": { keys: [jwk(publicKey, own)] } } },
    ],
    // The files are used, and only a note is there.
    [
      "has a space",
      {
        inputs: file(secrets([own, ` ${SECRET}`])),
        env: { GATEWAY_KEY_ID: own },
      },
    ],
    ["and OMEGA_HOST_EVENTS_KEY_ID", { env: { APP_KEY_ID: own } }],
  ];
  const notes = ["has a space", "and OMEGA_HOST_EVENTS_KEY_ID"];
  for (const [wanted, change] of cases) {
    const { text, status } = copy(t, change);
    assert.equal(status, notes.includes(wanted) ? 0 : 1, wanted);
    assert.ok(text.includes(wanted), wanted);
    const names = [own, own.slice(0, 16), own.slice(-16), SECRET, "prod-1"];
    for (const name of names)
      assert.ok(!text.includes(name), wanted);
  }
});

test("a private key that is no longer named does not stay in the volume", (t) => {
  const { out, app } = copy(t);
  assert.ok(app["issuer.pem"]);
  const later = copy(t, { inputs: { "issuer.pem": "unset" }, volumes: out });
  assert.equal(later.status, 0, later.text);
  assert.ok(!("issuer.pem" in later.app));
  // The last line, which the installer repeats when nobody can open Omega.
  assert.match(later.text, /^If you give Future AGI a signing key .*\n$/);
  assert.match(later.text, /set OMEGA_ISSUER_PRIVATE_KEY_PATH in/);
  // Unless .env says that Future AGI has its key from somewhere else.
  const elsewhere = copy(t, {
    inputs: { "issuer.pem": "unset" },
    env: { SIGNING_KEY_ELSEWHERE: "/run/own/issuer.pem" },
  });
  assert.equal(elsewhere.text, "The key files are in place.\n");
});
