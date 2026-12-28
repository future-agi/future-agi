/**
 * Gives each container of a self-hosted Omega its own copy of the key files it reads.
 *
 * The `omega-keys-init` service of deploy/docker-compose.omega.*.yml runs this as root on every
 * `up`: the files come in under /in, and /out has one volume per service that reads them. A copy
 * belongs to the user of its service, so a 0600 file works whoever owns it on the host, and no
 * container sees a key it does not need.
 *
 * All or nothing: when a file or a setting is wrong the volumes are left empty and this ends
 * with 1, after one line that names the setting. The Omega services then have no keys and refuse
 * to start; Future AGI itself never waits for a success. A message names settings and says how
 * many keys a file has. It holds no part of a file and no value from .env, key names included.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const IN = process.env.KEYS_IN || "/in";
const OUT = process.env.KEYS_OUT || "/out";
const SECRETS = "OMEGA_HOST_EVENTS_SECRETS_FILE";
const JWKS = "OMEGA_ASSERTION_JWKS_FILE";
const PRIVATE_KEY = "OMEGA_ISSUER_PRIVATE_KEY_PATH";
const OMEGA_USER = 1000;
// The end of the names of files this run is still writing. Another run may be at the same volumes.
const UNFINISHED = `.${crypto.randomUUID()}.new`;
// What a public RSA key is made of, and what only a private or a shared one has (RFC 7518).
const PUBLIC_FIELDS = ["kty", "kid", "alg", "use", "n", "e"];
const PRIVATE_FIELDS = ["d", "p", "q", "dp", "dq", "qi", "oth", "k"];

class Refused extends Error {}
const refuse = (message) => {
  throw new Refused(message);
};

function readNamedFile(name, setting) {
  const file = path.join(IN, name);
  const stat = fs.statSync(file, { throwIfNoEntry: false });
  // Docker makes an empty folder of a host path that does not exist.
  if (!stat?.isFile() || stat.size === 0)
    refuse(`${setting} in .env does not name a file with content.`);
  return fs.readFileSync(file);
}

function parseKeys(raw, setting) {
  let parsed;
  try {
    parsed = JSON.parse(raw.toString("utf8"));
  } catch {
    refuse(`The file in ${setting} is not JSON.`);
  }
  const keys = Array.isArray(parsed?.keys) ? parsed.keys : [];
  if (keys.length === 0)
    refuse(`The file in ${setting} has no list of keys.`);
  return { parsed, keys };
}

const count = (keys) => (keys.length === 1 ? "1 key" : `${keys.length} keys`);

/** The secret `keyId` names in the shared file. `keyIdSetting` is where that name comes from. */
function namedSecret(raw, keyId, keyIdSetting) {
  const { keys } = parseKeys(raw, SECRETS);
  const chosen = keys.filter((key) => key?.keyId === keyId);
  if (chosen.length === 0)
    refuse(
      `The file in ${SECRETS} has ${count(keys)}, and ${keyIdSetting} (default: selfhost-1) names none of them. Set it in .env to the "keyId" of one.`,
    );
  if (chosen.length > 1)
    refuse(
      `${keyIdSetting} (default: selfhost-1) names ${chosen.length} of the ${count(keys)} in the file in ${SECRETS}. Give each a name of its own.`,
    );
  const { secret } = chosen[0];
  if (typeof secret !== "string" || Buffer.byteLength(secret, "utf8") < 32)
    refuse(
      `The secret in ${SECRETS} that ${keyIdSetting} (default: selfhost-1) names has to be 32 bytes or more.`,
    );
  return secret;
}

/**
 * The bare secret Future AGI signs its messages to Omega with, or null when it cannot. The
 * gateway and Omega EE work without it, so a fault that is only here does not stop them.
 */
function futureAgiSecret(raw, keyId, gatewaySecret) {
  let secret = gatewaySecret;
  try {
    if (keyId) secret = namedSecret(raw, keyId, "OMEGA_HOST_EVENTS_KEY_ID");
  } catch (error) {
    if (!(error instanceof Refused)) throw error;
    note(
      `${error.message} Omega works, but until then Future AGI cannot tell it who was removed.`,
    );
    return null;
  }
  // Future AGI drops spaces around it and the others do not, so what it signs would be refused.
  if (secret !== secret.trim()) {
    note(
      `The secret in ${SECRETS} has a space at its start or end. Omega works, but Future AGI cannot tell it who was removed: use a secret without one, here and at Omega EE.`,
    );
    return null;
  }
  return secret;
}

function checkIssuer(issuer) {
  let url;
  try {
    url = new URL(issuer);
  } catch {
    url = null;
  }
  if (
    url?.protocol !== "https:" ||
    /\s/.test(issuer) ||
    url.username ||
    url.password ||
    url.search ||
    url.hash
  )
    refuse(
      "OMEGA_ASSERTION_ISSUER has to be an https:// address without a user name, `?` or `#`.",
    );
}

/** The public fields of the keys in the file: every Omega service gets them. */
function publicKeySet(raw) {
  const { parsed, keys } = parseKeys(raw, JWKS);
  if ([parsed, ...keys].some((key) => PRIVATE_FIELDS.some((name) => key?.[name])))
    refuse(
      `The file in ${JWKS} holds a private key. Leave only the public half in it.`,
    );
  return keys.map((key) =>
    Object.fromEntries(
      PUBLIC_FIELDS.filter((name) => key?.[name] !== undefined).map((name) => [
        name,
        key[name],
      ]),
    ),
  );
}

/** The private key, or null when .env names none. */
function issuerKey(publicKeys, signingKeyId) {
  const file = path.join(IN, "issuer.pem");
  // Compose mounts /dev/null here while the setting is empty.
  if (fs.statSync(file, { throwIfNoEntry: false })?.isCharacterDevice())
    return null;
  const pem = readNamedFile("issuer.pem", PRIVATE_KEY);
  let half;
  try {
    half = crypto.createPublicKey(crypto.createPrivateKey(pem));
  } catch {
    refuse(
      `The file in ${PRIVATE_KEY} is not a private key without a password.`,
    );
  }
  const same = publicKeys.filter((key) => {
    try {
      return crypto.createPublicKey({ key, format: "jwk" }).equals(half);
    } catch {
      return false;
    }
  });
  if (same.length === 0)
    refuse(
      `The files in ${PRIVATE_KEY} and ${JWKS} are not the two halves of one key.`,
    );
  if (!same.some((key) => key.kid === signingKeyId))
    refuse(
      `The file in ${JWKS} has ${count(publicKeys)}, and OMEGA_SQUAD_DELEGATION_KEY_ID (default: selfhost-1) does not name the one that belongs to ${PRIVATE_KEY}. Set it in .env to the "kid" of that key.`,
    );
  return pem;
}

let noted = false;
/** Something to put right that does not stop Omega. bin/install repeats the last line of the log. */
function note(message) {
  noted = true;
  console.log(message);
}

/** What each volume holds: { volume: { owner, files: { name: content } } }. */
function plan(env) {
  const secrets = readNamedFile("host-events-secrets.json", SECRETS);
  const publicKeys = publicKeySet(readNamedFile("jwks.json", JWKS));
  const gatewaySecret = namedSecret(
    secrets,
    // KEY_ID: a container made before the setting had this name starts with the script of today.
    env.GATEWAY_KEY_ID || env.KEY_ID,
    "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID",
  );
  checkIssuer(env.ISSUER);
  const pem = issuerKey(publicKeys, env.SIGNING_KEY_ID);
  if (!pem && !env.SIGNING_KEY_ELSEWHERE)
    note(
      `If you give Future AGI a signing key of your own in another way, nothing is to be done. If not, set ${PRIVATE_KEY} in .env: nobody can open Omega without it.`,
    );
  const secret = futureAgiSecret(secrets, env.APP_KEY_ID, gatewaySecret);
  const publicSet = { keys: publicKeys };
  return {
    gateway: {
      owner: OMEGA_USER,
      files: {
        "host-events-secrets.json": secrets,
        "jwks.json": JSON.stringify(publicSet),
      },
    },
    "omega-ee": {
      owner: OMEGA_USER,
      files: {
        "host-events-secrets.json": secrets,
        // What Omega EE trusts: sessions this issuer signed with these keys.
        "host-assertions.json": JSON.stringify({
          schemaVersion: "omega-host-assertions/v1",
          issuer: env.ISSUER,
          audience: "omega-squad",
          jwks: publicSet,
          bindings: [],
          justInTime: true,
        }),
      },
    },
    app: {
      owner: /^(1|true|yes|on)$/i.test((env.APP_AS_ROOT ?? "").trim())
        ? 0
        : Number(env.APP_USER),
      files: {
        ...(secret ? { "host-events-secret": secret } : {}),
        "host-events-secrets.json": secrets,
        ...(pem ? { "issuer.pem": pem } : {}),
      },
    },
  };
}

function fill(volume, owner, files) {
  const folder = path.join(OUT, volume);
  const asRoot = process.getuid?.() === 0;
  if (asRoot) fs.chownSync(folder, owner, owner);
  fs.chmodSync(folder, 0o700);
  for (const [name, content] of Object.entries(files)) {
    const next = path.join(folder, name + UNFINISHED);
    fs.writeFileSync(next, content, { mode: 0o400, flag: "wx" });
    if (asRoot) fs.chownSync(next, owner, owner);
    fs.renameSync(next, path.join(folder, name));
  }
  keepOnly(volume, Object.keys(files));
}

/** A key that is no longer configured does not stay in a volume. */
function keepOnly(volume, wanted) {
  const folder = path.join(OUT, volume);
  for (const name of fs.readdirSync(folder)) {
    const file = path.join(folder, name);
    if (!wanted.includes(name) && !isWrittenByAnother(name, file))
      fs.rmSync(file, { recursive: true, force: true });
  }
}

/** After a minute an unfinished file is what a run that was killed left behind. */
function isWrittenByAnother(name, file) {
  if (!name.endsWith(".new") || name.endsWith(UNFINISHED)) return false;
  const stat = fs.statSync(file, { throwIfNoEntry: false });
  return Boolean(stat) && Date.now() - stat.mtimeMs < 60_000;
}

process.umask(0o077);
try {
  for (const [volume, { owner, files }] of Object.entries(plan(process.env)))
    fill(volume, owner, files);
  // The log goes on from start to start, so the end of a good one is told from an old fault.
  if (!noted) console.log("The key files are in place.");
} catch (error) {
  process.exitCode = 1;
  console.error(
    `${error instanceof Refused ? error.message : `The key files could not be copied (${error.code ?? error.name}).`} Omega does not start until this is put right; Future AGI runs without it. See deploy/README.md, Omega gateway.`,
  );
  for (const volume of ["gateway", "omega-ee", "app"]) keepOnly(volume, []);
}
