import {
  InMemoryMemoryStore,
  memorySnapshotBundleFingerprint,
} from "@future-agi/omega-memory";
import { ProtocolError } from "./frame.mjs";

const MOST_BYTES = 512 * 1024;
const MOST_RECORDS = 1000;
const LONGEST_QUERY = 4000; // characters, counted as Python counts them

// The host has already chosen the workspace. The store wants a tenant all the same.
const TENANT = { orgId: "host", workspaceId: "host" };

const isRecord = (record) =>
  typeof record?.id === "string" &&
  typeof record.text === "string" &&
  typeof record.updated_at === "string";

function isRequest({ query, limit, records }, bytes) {
  return (
    bytes <= MOST_BYTES &&
    typeof query === "string" &&
    [...query].length <= LONGEST_QUERY &&
    Number.isSafeInteger(limit) &&
    limit >= 0 &&
    Array.isArray(records) &&
    records.length <= MOST_RECORDS &&
    records.every(isRecord) &&
    new Set(records.map((record) => record.id)).size === records.length
  );
}

// Omega's word search takes `cost_per_chat` for one word, and most keys look like that.
const inWords = (text) => text.replaceAll("_", " ");

// A date that cannot be read makes a record old. It must not cost the others their order.
const isoDate = (text) => new Date(Date.parse(text) || 0).toISOString();

const stored = ({ id, text, updated_at }) => ({
  ...TENANT,
  id,
  scope: "workspace",
  kind: "semantic",
  content: inWords(text),
  tags: [],
  importance: 0.5,
  createdAt: isoDate(updated_at),
  updatedAt: isoDate(updated_at),
  metadata: {},
});

/** The IDs of the records that share words with the question, best first. */
export async function rankRequest(request, bytes) {
  if (!isRequest(request, bytes)) throw new ProtocolError("bad_frame");
  const { query, limit, records } = request;
  if (limit === 0 || records.length === 0 || query.trim() === "") return [];

  const store = new InMemoryMemoryStore({
    embedder: null,
    lexical: true,
    tenancy: "multi-tenant",
    // The gate refuses all records when one of them looks like a secret. This store lives
    // for one request and only IDs leave it, so there is nothing to protect here.
    writeGate: false,
  });
  const bundle = {
    ...(await store.exportSnapshot()),
    records: records.map(stored),
  };
  await store.restoreSnapshot(
    { ...bundle, fingerprint: memorySnapshotBundleFingerprint(bundle) },
    { orgId: TENANT.orgId },
  );
  const hits = await store.search({
    ...TENANT,
    text: inWords(query),
    scopes: ["workspace"],
    limit,
  });
  return hits.map((hit) => hit.record.id);
}
