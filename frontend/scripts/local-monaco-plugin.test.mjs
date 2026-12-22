import assert from "node:assert/strict";
import { test } from "node:test";
import {
  isUnusedMonacoLocaleFile,
  loadInstalledDomPurify,
  localMonacoPlugin,
  patchMonacoSanitizer,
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

test("localMonacoPlugin omits non-English locale packs and replaces embedded DOMPurify", () => {
  const emitted = new Map();
  const plugin = localMonacoPlugin();
  plugin.configResolved({ command: "build" });
  plugin.buildStart.call({
    emitFile(entry) {
      emitted.set(entry.fileName, entry.source);
    },
  });
  assert.ok(emitted.has("assets/monaco/vs/loader.js"));
  assert.ok(emitted.has("assets/monaco/vs/editor/editor.main.js"));
  assert.ok(emitted.has("assets/monaco/vs/editor/editor.main.nls.js"));
  assert.ok(emitted.has("assets/monaco/vs/language/json/jsonWorker.js"));
  assert.ok(emitted.has("assets/monaco/sanitizer-manifest.json"));
  assert.ok(
    ![...emitted.keys()].some((name) => /\.nls\.[^.]+\.js$/.test(name)),
    "unexpected non-English Monaco locale file emitted",
  );

  const installed = loadInstalledDomPurify();
  const editorMain = Buffer.from(
    emitted.get("assets/monaco/vs/editor/editor.main.js"),
  ).toString("utf8");
  assert.equal(editorMain.includes("DOMPurify 3.0.5"), false);
  assert.equal(editorMain.includes(`DOMPurify ${installed.version}`), true);

  const manifest = JSON.parse(
    String(emitted.get("assets/monaco/sanitizer-manifest.json")),
  );
  assert.equal(manifest.sanitizer_version, installed.version);
  assert.equal(manifest.editor_main_path, "assets/monaco/vs/editor/editor.main.js");
  assert.notEqual(manifest.source_sha256, manifest.patched_sha256);
});

test("patchMonacoSanitizer fails closed when upstream markers are missing", () => {
  assert.throws(
    () =>
      patchMonacoSanitizer("console.log(1);", {
        version: "3.5.1",
        source: "module.exports = {};",
      }),
    /Expected exactly 1 embedded DOMPurify banner/,
  );
});
