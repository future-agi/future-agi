import { expect, it } from "vitest";
import { orgRemovalScope } from "../disconnect-losses";

const app = {
  name: "Slate Mail",
  servers: [
    { server_id: "slate", provider: "oauth", credential_mode: "per_user" },
  ],
  providers: [
    {
      id: "oauth",
      credential: { mode: "per_user", kind: "oauth" },
      connect: { configure_oauth: true },
    },
  ],
};
const freshOwn = (status, server_id = "slate") => ({
  isSuccess: true,
  data: [{ server_id, status }],
});

it.each([null, "revoked"])(
  "uses setup-only for fresh unsigned own status %s without inferring anyone else's status",
  (status) => {
    expect(orgRemovalScope(app, { ownRead: freshOwn(status) })).toMatchObject({
      actionClass: "setup_only",
      label: "Remove setup",
      confirm: "Remove setup for everyone",
      examples: [
        "Any gateway sign-ins people made for Slate Mail.",
        "The organization's OAuth setup for Slate Mail.",
      ],
    });
  },
);

it.each([
  ["failed", { ...freshOwn(null), isSuccess: false }],
  ["pending", { ...freshOwn(null), isFetching: true }],
  ["stale", { ...freshOwn(null), isStale: true }],
  ["different server", freshOwn(null, "other")],
  ["unchecked active grant", freshOwn("active")],
  ["expired grant", freshOwn("expired")],
])("keeps organization scope broad with %s own evidence", (_, ownRead) => {
  expect(orgRemovalScope(app, { ownRead }).actionClass).toBe("everyone");
});

it("declines to infer a count from an incomplete member snapshot", () => {
  const result = orgRemovalScope({
    ...app,
    servers: [
      {
        ...app.servers[0],
        accounts: [
          { status: "active", mine: true },
          { status: "active", mine: false },
          { status: "revoked", mine: false },
        ],
      },
    ],
  });
  expect(result.examples[0]).toBe(
    "Everyone’s gateway sign-ins for Slate Mail, including yours.",
  );
});

it("names a known shared grant without calling it a vendor account", () => {
  const shared = {
    ...app.servers[0],
    credential_mode: "shared",
    connected: true,
  };
  const result = orgRemovalScope(
    { ...app, servers: [shared] },
    { ownRead: freshOwn(null) },
  );
  expect(result.actionClass).toBe("everyone");
  expect(result.examples).toContain(
    "The organization’s shared gateway sign-in for Slate Mail.",
  );
});

it("calls a card with a missing provider unclassifiable", () => {
  expect(
    orgRemovalScope({ ...app, providers: [] }, { ownRead: freshOwn(null) })
      .actionClass,
  ).toBe("everyone");
});

it("treats omitted raw cards as a coverage gap without disclosing them", () => {
  const rawApp = {
    servers: [...app.servers, { server_id: "hidden", provider: "hidden" }],
  };
  expect(
    orgRemovalScope(app, { rawApp, ownRead: freshOwn(null) }).actionClass,
  ).toBe("everyone");
});
