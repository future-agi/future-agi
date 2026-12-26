import assert from "node:assert/strict";
import { test } from "node:test";
import {
  isUnusedMonacoLocaleFile,
  localMonacoPlugin,
} from "./local-monaco-plugin.mjs";

test("isUnusedMonacoLocaleFile skips non-English Monaco locale packs only", () => {
  assert.equal(isUnusedMonacoLocaleFile("editor.main.nls.de.js"), true);
  assert.equal(isUnusedMonacoLocaleFile("editor.main.nls.zh-cn.js"), true);
  assert.equal(isUnusedMonacoLocaleFile("simpleWorker.nls.ja.js"), true);
  assert.equal(isUnusedMonacoLocaleFile("editor.main.nls.js"), false);
  assert.equal(isUnusedMonacoLocaleFile("editor.main.js"), false);
  assert.equal(isUnusedMonacoLocaleFile("loader.js"), false);
  assert.equal(isUnusedMonacoLocaleFile("tsWorker.js"), false);
  assert.equal(isUnusedMonacoLocaleFile("codicon.ttf"), false);
});

test("localMonacoPlugin omits non-English locale packs and keeps English and language workers", () => {
  const emitted = [];
  const plugin = localMonacoPlugin();
  plugin.configResolved({ command: "build" });
  plugin.buildStart.call({
    emitFile(entry) {
      emitted.push(entry.fileName);
    },
  });
  assert.ok(emitted.includes("assets/monaco/vs/loader.js"));
  assert.ok(emitted.includes("assets/monaco/vs/editor/editor.main.js"));
  assert.ok(emitted.includes("assets/monaco/vs/editor/editor.main.nls.js"));
  assert.ok(emitted.includes("assets/monaco/vs/language/json/jsonWorker.js"));
  assert.ok(
    !emitted.some((name) => /\.nls\.[^.]+\.js$/.test(name)),
    "unexpected non-English Monaco locale file emitted",
  );
});
