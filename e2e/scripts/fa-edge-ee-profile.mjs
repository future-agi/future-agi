// HR-CJ-01 attach contract, shaped like cloud-mode contract 713. Public metadata
// only: never source profile.env, list the overlay, or open private service files.
import { existsSync, lstatSync, readFileSync, realpathSync } from "node:fs";
import path from "node:path";

export const FA_EDGE_EE_PROFILE = "fa-edge-ee";
export const FA_EDGE_EE_OVERLAY = "E2E_FA_EDGE_EE_OVERLAY";
export const FA_EDGE_EE_URLS = [
  "E2E_APP_URL",
  "E2E_API_URL",
  "E2E_GATEWAY_URL",
  "E2E_COLLECTOR_URL",
  "E2E_MOCK_LLM_URL",
  "E2E_WEBHOOK_SINK_URL",
  "E2E_MAIL_SINK_URL",
  "E2E_CH_URL",
  "E2E_PG_URL",
  "E2E_REDIS_URL",
  "E2E_CONSOLE_URL",
  "E2E_EDGE_URL",
  "E2E_EE_URL",
];
const KEYS = [
  "E2E_PROFILE",
  "E2E_STACK",
  "E2E_COMPOSE_PROJECT",
  FA_EDGE_EE_OVERLAY,
  ...FA_EDGE_EE_URLS,
];
const refuse = () => {
  throw new Error("fa-edge-ee: invalid public profile metadata");
};

export function parseFaEdgeEeProfile(source, format) {
  let raw;
  try {
    if (format === "json") raw = JSON.parse(source);
    else if (format === "env") {
      raw = Object.create(null);
      for (const line of source.split(/\r?\n/)) {
        if (!line.trim() || line.trimStart().startsWith("#")) continue;
        const m = /^(?:export )?([A-Z][A-Z0-9_]*)=(.*)$/.exec(line);
        if (!m || Object.hasOwn(raw, m[1])) refuse();
        let value = m[2];
        if (
          (value.startsWith('"') && value.endsWith('"')) ||
          (value.startsWith("'") && value.endsWith("'"))
        )
          value = value.slice(1, -1);
        raw[m[1]] = value;
      }
    } else refuse();
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) refuse();
    const env = {};
    for (const key of KEYS) {
      if (!Object.hasOwn(raw, key)) continue;
      if (
        typeof raw[key] !== "string" ||
        !raw[key] ||
        /[\r\n\0`$]/.test(raw[key])
      )
        refuse();
      env[key] = raw[key];
    }
    if (
      env.E2E_PROFILE !== FA_EDGE_EE_PROFILE ||
      env.E2E_STACK !== "standalone" ||
      !/^futureagi-e2e-fa-edge-ee-[a-z0-9][a-z0-9-]{1,50}$/.test(
        env.E2E_COMPOSE_PROJECT ?? "",
      )
    )
      refuse();
    for (const key of FA_EDGE_EE_URLS) {
      if (!env[key]) refuse(); // Never inherit a stock endpoint for a missing service.
      const url = new URL(env[key]);
      const protocols =
        key === "E2E_PG_URL"
          ? ["postgresql:"]
          : key === "E2E_REDIS_URL"
            ? ["redis:"]
            : ["http:", "https:"];
      if (
        !protocols.includes(url.protocol) ||
        !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) ||
        url.hash ||
        url.search
      )
        refuse();
      if (protocols.includes("http:") && (url.username || url.password))
        refuse();
      if (
        !["E2E_PG_URL", "E2E_REDIS_URL", "E2E_CONSOLE_URL"].includes(key) &&
        url.pathname !== "/"
      )
        refuse();
    }
    return env;
  } catch {
    return refuse();
  } // Parser errors must not echo credentials or metadata values.
}

export function loadFaEdgeEeProfile(overlay, checkout) {
  if (!overlay) throw new Error("fa-edge-ee requires E2E_FA_EDGE_EE_OVERLAY");
  if (process.platform !== "linux")
    throw new Error("fa-edge-ee profiles are VM-only");
  try {
    if (!path.isAbsolute(overlay)) refuse();
    const dir = realpathSync(overlay),
      root = realpathSync(checkout);
    if (dir === root || dir.startsWith(root + path.sep)) refuse();
    for (let parent = dir; ; parent = path.dirname(parent)) {
      if (existsSync(path.join(parent, ".git"))) refuse();
      if (parent === path.dirname(parent)) break;
    }
    const candidates = ["json", "env"].filter((format) =>
      existsSync(path.join(dir, `profile.${format}`)),
    );
    if (!candidates.length) refuse();
    const profiles = candidates.map((format) => {
      const file = path.join(dir, `profile.${format}`);
      const stat = lstatSync(file);
      if (
        !stat.isFile() ||
        realpathSync(file) !== file ||
        stat.size > 64 * 1024
      )
        refuse();
      const env = parseFaEdgeEeProfile(readFileSync(file, "utf8"), format);
      if (
        env[FA_EDGE_EE_OVERLAY] &&
        realpathSync(env[FA_EDGE_EE_OVERLAY]) !== dir
      )
        refuse();
      return { ...env, [FA_EDGE_EE_OVERLAY]: dir };
    });
    // Both public files may exist; ambiguity must never select stale endpoints.
    if (
      profiles.length === 2 &&
      KEYS.some((key) => profiles[0][key] !== profiles[1][key])
    )
      refuse();
    return profiles[0];
  } catch {
    throw new Error(
      "fa-edge-ee: overlay missing, unsafe, or inconsistent; public profile.json/profile.env required",
    );
  }
}
