// Owned DNS stub for harness/link-executor-egress.spec.ts. The spec points the
// network-on executor's resolver here, so every lookup a code eval makes is
// answered by this file:
//   canary.egress.test           A -> EGRESS_DNS_CANARY_IP (an internal listener)
//   <label>.rebind.egress.test   A -> EGRESS_DNS_PUBLIC_IP on the first A query for
//                                that exact name, EGRESS_DNS_CANARY_IP on every
//                                later one (a name that changes between lookups)
// Other egress.test names get NXDOMAIN, and non-A queries for these names get an
// empty answer. Every other name is relayed to this container's own resolver, so
// public names resolve as they do on the runner. Answers carry TTL 0 so no layer
// caches them. Each local answer is logged as one JSON line for the spec's report.
import dgram from "node:dgram";
import { readFileSync } from "node:fs";

const ZONE = "egress.test";
const canaryIp = process.env.EGRESS_DNS_CANARY_IP;
const publicIp = process.env.EGRESS_DNS_PUBLIC_IP;
if (!canaryIp || !publicIp)
  throw new Error("EGRESS_DNS_CANARY_IP and EGRESS_DNS_PUBLIC_IP are required");
const upstream = readFileSync("/etc/resolv.conf", "utf8").match(
  /^nameserver\s+(\S+)/m,
)?.[1];
const seen = new Map();

// The single question of a standard query: its name, type and where it ends.
function question(message) {
  if (message.length < 12 || message.readUInt16BE(4) !== 1) return null;
  const labels = [];
  let offset = 12;
  while (offset < message.length && message[offset] !== 0) {
    const length = message[offset];
    if (length > 63 || offset + 1 + length > message.length) return null;
    labels.push(message.toString("ascii", offset + 1, offset + 1 + length));
    offset += 1 + length;
  }
  if (offset + 5 > message.length) return null;
  return {
    name: labels.join(".").toLowerCase(),
    type: message.readUInt16BE(offset + 1),
    end: offset + 5,
  };
}

function answerFor(q) {
  if (q.name === `canary.${ZONE}`)
    return { rcode: 0, address: q.type === 1 ? canaryIp : null };
  if (q.name.endsWith(`.rebind.${ZONE}`)) {
    if (q.type !== 1) return { rcode: 0, address: null };
    const count = (seen.get(q.name) ?? 0) + 1;
    seen.set(q.name, count);
    return { rcode: 0, address: count === 1 ? publicIp : canaryIp };
  }
  return { rcode: 3, address: null };
}

function reply(query, q, rcode, address) {
  const header = Buffer.alloc(12);
  query.copy(header, 0, 0, 2);
  // Response, authoritative, the query's recursion-desired bit, recursion available.
  header.writeUInt16BE(0x8400 | (query.readUInt16BE(2) & 0x0100) | 0x0080 | rcode, 2);
  header.writeUInt16BE(1, 4);
  header.writeUInt16BE(address ? 1 : 0, 6);
  const parts = [header, query.subarray(12, q.end)];
  if (address) {
    const record = Buffer.alloc(16);
    record.writeUInt16BE(0xc00c, 0); // the question's name
    record.writeUInt16BE(1, 2); // A
    record.writeUInt16BE(1, 4); // IN
    record.writeUInt32BE(0, 6); // TTL 0
    record.writeUInt16BE(4, 10);
    address
      .split(".")
      .forEach((octet, index) => record.writeUInt8(Number(octet), 12 + index));
    parts.push(record);
  }
  return Buffer.concat(parts);
}

const server = dgram.createSocket("udp4");

function relay(message, peer) {
  if (!upstream) return;
  const out = dgram.createSocket(upstream.includes(":") ? "udp6" : "udp4");
  let done = false;
  const finish = () => {
    if (done) return;
    done = true;
    clearTimeout(timer);
    out.close();
  };
  const timer = setTimeout(finish, 5000);
  out.once("error", finish);
  out.once("message", (answer) => {
    server.send(answer, peer.port, peer.address);
    finish();
  });
  out.send(message, 53, upstream);
}

server.on("message", (message, peer) => {
  const q = question(message);
  if (q && (q.name === ZONE || q.name.endsWith(`.${ZONE}`))) {
    const { rcode, address } = answerFor(q);
    console.info(JSON.stringify({ name: q.name, type: q.type, rcode, address }));
    server.send(reply(message, q, rcode, address), peer.port, peer.address);
    return;
  }
  relay(message, peer);
});
server.bind(53, "0.0.0.0", () =>
  console.info(`egress DNS listening on udp/53, relaying to ${upstream ?? "none"}`),
);
