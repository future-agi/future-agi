// The adopted Console union needs the signed-trigger credential class; it must not
// be mistaken for an ordinary host assertion or accepted on an unrelated route.
import test from "node:test";
import assert from "node:assert/strict";
import { fixtureManifest, fixturePolicy } from "./helpers.mjs";

const eventPath = "/workspace/x-fixture/hooks/{id}/x-fixture-ingress";
const triggerPolicy = fixturePolicy((raw) => ({
  ...raw,
  triggerSignature: [`POST ${eventPath}`],
}));

function compileUnion(edit = () => {}, policy = triggerPolicy) {
  return fixtureManifest((raw) => {
    const event = raw.routes.find(
      (route) => route.credential === "trigger-signature",
    );
    assert.ok(event);
    event.path = eventPath;
    edit(raw, event);
    return raw;
  }, policy);
}

test("the union compiles signed trigger events with their dedicated credential", () => {
  const event = compileUnion().routes.find(
    (route) => route.method === "POST" && route.path === eventPath,
  );
  assert.ok(event);
  assert.equal(event.credential, "trigger-signature");
  assert.throws(
    () =>
      compileUnion((_, event) => {
        event.credential = "trigger-signature-typo";
      }),
    /unknown credential class/,
  );
});

test("the signed-trigger credential cannot authorize another union route", () => {
  for (const method of ["GET", "POST"]) {
    assert.throws(
      () =>
        compileUnion((raw) => {
          const other = raw.routes.find(
            (route) =>
              route.method === method &&
              route.path === "/workspace/x-fixture/alpha",
          );
          assert.ok(other);
          other.credential = "trigger-signature";
        }),
      /cannot use trigger signatures/,
    );
  }
});

test("the signed-trigger route requires an explicit gateway policy entry", () => {
  const policy = fixturePolicy((raw) => ({ ...raw, triggerSignature: [] }));
  assert.throws(
    () => compileUnion(undefined, policy),
    /cannot use trigger signatures/,
  );
});
