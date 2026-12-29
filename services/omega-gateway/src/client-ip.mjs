// Trusted proxy CIDR parsing and right-to-left X-Forwarded-For resolution.
//
// When trusted proxy CIDRs are configured (OMEGA_GATEWAY_TRUSTED_PROXIES or
// TRUSTED_PROXY_CIDRS), X-Forwarded-For is only consulted when the direct socket
// peer matches a trusted CIDR, and walked right-to-left skipping trusted hops so
// client-chosen leftmost values can never spoof the derived client IP.
import net from "node:net";

const IPV4_BITS = 32n;
const IPV6_BITS = 128n;
const IPV4_MASK_ALL = (1n << IPV4_BITS) - 1n;
const IPV6_MASK_ALL = (1n << IPV6_BITS) - 1n;

function ipv4ToBigInt(ip) {
  const parts = ip.split(".");
  if (parts.length !== 4) return null;
  let value = 0n;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const n = Number(part);
    if (n < 0 || n > 255) return null;
    value = (value << 8n) | BigInt(n);
  }
  return value;
}

function ipv6ToBigInt(ip) {
  let text = ip.toLowerCase();
  const lastColon = text.lastIndexOf(":");
  if (lastColon !== -1 && text.slice(lastColon + 1).includes(".")) {
    const v4 = ipv4ToBigInt(text.slice(lastColon + 1));
    if (v4 === null) return null;
    const hi = ((v4 >> 16n) & 0xffffn).toString(16);
    const lo = (v4 & 0xffffn).toString(16);
    text = `${text.slice(0, lastColon)}:${hi}:${lo}`;
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  const missing =
    halves.length === 2 ? 8 - (left.length + right.length) : 8 - left.length;
  if (halves.length === 1 && left.length !== 8) return null;
  if (halves.length === 2 && missing < 1) return null;
  const groups = [
    ...left,
    ...Array.from({ length: Math.max(0, missing) }, () => "0"),
    ...right,
  ];
  if (groups.length !== 8) return null;
  let value = 0n;
  for (const group of groups) {
    if (!/^[0-9a-f]{1,4}$/.test(group)) return null;
    value = (value << 16n) | BigInt(Number.parseInt(group, 16));
  }
  return value;
}

/**
 * Normalizes an IP address string (stripping brackets/zone IDs and unwrapping
 * IPv4-mapped IPv6 addresses like `::ffff:127.0.0.1` to `127.0.0.1`).
 * Returns `null` when not a valid IPv4 or IPv6 address.
 */
export function normalizeIp(raw) {
  if (typeof raw !== "string") return null;
  let value = raw.trim();
  if (!value) return null;
  if (value.startsWith("[") && value.endsWith("]")) {
    value = value.slice(1, -1);
  }
  const zoneIndex = value.indexOf("%");
  if (zoneIndex !== -1) value = value.slice(0, zoneIndex);
  const family = net.isIP(value);
  if (family === 4) return value;
  if (family === 6) {
    const num = ipv6ToBigInt(value);
    if (num === null) return null;
    // ::ffff:0:0/96 -> IPv4-mapped IPv6 address
    if ((num >> 32n) === 0xffffn) {
      const v4 = num & IPV4_MASK_ALL;
      return `${(v4 >> 24n) & 255n}.${(v4 >> 16n) & 255n}.${(v4 >> 8n) & 255n}.${v4 & 255n}`;
    }
    return value.toLowerCase();
  }
  return null;
}

function parseIpWithFamily(raw) {
  const normalized = normalizeIp(raw);
  if (!normalized) return null;
  const family = net.isIP(normalized);
  if (family === 4) {
    const value = ipv4ToBigInt(normalized);
    return value === null ? null : { family: 4, value, normalized };
  }
  if (family === 6) {
    const value = ipv6ToBigInt(normalized);
    return value === null ? null : { family: 6, value, normalized };
  }
  return null;
}

export function parseCidr(entry, settingName = "OMEGA_GATEWAY_TRUSTED_PROXIES") {
  const trimmed = String(entry ?? "").trim();
  if (!trimmed) throw new Error(`${settingName} contains an empty entry`);
  const slash = trimmed.indexOf("/");
  const ipPart = slash === -1 ? trimmed : trimmed.slice(0, slash);
  const prefixPart = slash === -1 ? null : trimmed.slice(slash + 1);
  const parsed = parseIpWithFamily(ipPart);
  if (!parsed) {
    throw new Error(`${settingName} contains an invalid IP or CIDR: ${trimmed}`);
  }
  const maxBits = parsed.family === 4 ? 32 : 128;
  let prefix = maxBits;
  if (prefixPart !== null) {
    if (!/^\d{1,3}$/.test(prefixPart)) {
      throw new Error(
        `${settingName} contains an invalid CIDR prefix: ${trimmed}`,
      );
    }
    prefix = Number(prefixPart);
    if (prefix < 0 || prefix > maxBits) {
      throw new Error(
        `${settingName} CIDR prefix out of range (0-${maxBits}): ${trimmed}`,
      );
    }
  }
  const totalBits = BigInt(maxBits);
  const allMask = parsed.family === 4 ? IPV4_MASK_ALL : IPV6_MASK_ALL;
  const mask =
    prefix === 0
      ? 0n
      : allMask ^ ((1n << (totalBits - BigInt(prefix))) - 1n);
  return Object.freeze({
    raw: trimmed,
    family: parsed.family,
    prefix,
    mask,
    network: parsed.value & mask,
  });
}

export function parseTrustedProxies(
  value,
  settingName = "OMEGA_GATEWAY_TRUSTED_PROXIES",
) {
  if (Array.isArray(value)) {
    return Object.freeze(
      value
        .map((item) =>
          typeof item === "object" && item !== null && "network" in item
            ? item
            : parseCidr(item, settingName),
        ),
    );
  }
  if (typeof value !== "string" || value.trim() === "") {
    return Object.freeze([]);
  }
  const entries = value
    .split(/[,\s]+/)
    .map((part) => part.trim())
    .filter(Boolean);
  return Object.freeze(entries.map((entry) => parseCidr(entry, settingName)));
}

export function isIpInCidrs(ip, cidrs) {
  if (!Array.isArray(cidrs) || cidrs.length === 0) return false;
  const parsed = parseIpWithFamily(ip);
  if (!parsed) return false;
  return cidrs.some(
    (cidr) =>
      cidr.family === parsed.family &&
      (parsed.value & cidr.mask) === cidr.network,
  );
}

export const DEFAULT_PROBE_CIDRS = parseTrustedProxies(
  "127.0.0.1/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,fe80::/10",
  "OMEGA_GATEWAY_PROBE_CIDRS",
);

/**
 * Resolves the real client IP for rate limiting and Django session exchange:
 *  - When `trustedProxies` CIDRs are configured, consult X-Forwarded-For ONLY
 *    if the socket peer matches a trusted CIDR, walking right-to-left while each
 *    hop is trusted.
 *  - When `trustedProxies` is empty and `trustedProxyHops > 0` (legacy fallback),
 *    take the `hops`-th entry from the right of X-Forwarded-For.
 *  - Otherwise return the normalized socket peer address (ignoring X-Forwarded-For).
 */
export function resolveClientIp(request, config = {}) {
  const rawPeer = request.socket?.remoteAddress || "";
  const peer = normalizeIp(rawPeer) ?? (rawPeer || "unknown");
  const trustedProxies = Array.isArray(config.trustedProxies)
    ? config.trustedProxies
    : [];

  if (trustedProxies.length > 0) {
    if (!isIpInCidrs(peer, trustedProxies)) {
      return peer;
    }
    const header = request.headers?.["x-forwarded-for"];
    if (typeof header !== "string" || header.trim() === "") {
      return peer;
    }
    const parts = header
      .split(",")
      .map((part) => part.trim())
      .filter(Boolean);
    let lastValid = peer;
    for (let i = parts.length - 1; i >= 0; i -= 1) {
      const hop = normalizeIp(parts[i]);
      if (!hop) return lastValid;
      lastValid = hop;
      if (!isIpInCidrs(hop, trustedProxies)) {
        return hop;
      }
    }
    return lastValid;
  }

  const hops = Number(config.trustedProxyHops || 0);
  if (hops > 0) {
    const chain = String(request.headers?.["x-forwarded-for"] || "")
      .split(",")
      .map((part) => part.trim())
      .filter(Boolean);
    if (chain.length >= hops) {
      const candidate = normalizeIp(chain[chain.length - hops]);
      if (candidate) return candidate;
    }
  }
  return peer;
}
