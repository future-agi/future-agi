import assert from "node:assert/strict";
import { fixtureManifest } from "./helpers.mjs";

/** Build a positive fixture with only the named synthetic hidden entries removed. */
export function visibleFamilyManifest(...families) {
  return fixtureManifest((source) => {
    for (const family of families) {
      assert.ok(
        Object.hasOwn(source.hidden, family),
        `Unknown hidden family: ${family}`,
      );
      delete source.hidden[family];
    }
    return source;
  });
}
