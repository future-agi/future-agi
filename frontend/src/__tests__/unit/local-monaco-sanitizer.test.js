import vm from "node:vm";
import { describe, expect, it } from "vitest";
import {
  loadInstalledDomPurify,
  localMonacoPlugin,
  patchMonacoSanitizer,
} from "../../../scripts/local-monaco-plugin.mjs";

const EXTRACT_MODULE_START = 'define("vs/base/browser/dompurify/dompurify",function(){';
const EXTRACT_MODULE_END = "return module.exports})";

describe("localMonacoPlugin embedded sanitizer", () => {
  it("replaces Monaco embedded DOMPurify 3.0.5 with the installed dompurify runtime in build output", () => {
    const emitted = new Map();
    const plugin = localMonacoPlugin();
    plugin.configResolved({ command: "build" });
    plugin.buildStart.call({
      emitFile(entry) {
        emitted.set(entry.fileName, entry.source);
      },
    });

    const installed = loadInstalledDomPurify();
    const editorMain = Buffer.from(
      emitted.get("assets/monaco/vs/editor/editor.main.js"),
    ).toString("utf8");

    expect(editorMain).not.toContain("DOMPurify 3.0.5");
    expect(editorMain).toContain(`DOMPurify ${installed.version}`);
    expect(editorMain).not.toContain("sourceMappingURL=purify.min.js.map");

    const manifest = JSON.parse(
      String(emitted.get("assets/monaco/sanitizer-manifest.json")),
    );
    expect(manifest.sanitizer_version).toBe(installed.version);
    expect(manifest.source_sha256).not.toBe(manifest.patched_sha256);

    const start = editorMain.indexOf(EXTRACT_MODULE_START);
    const end = editorMain.indexOf(EXTRACT_MODULE_END, start);
    expect(start).toBeGreaterThan(-1);
    expect(end).toBeGreaterThan(start);

    const moduleSnippet = editorMain.slice(
      start,
      end + EXTRACT_MODULE_END.length,
    );
    let capturedFactory = null;
    const defineStub = (name, factory) => {
      expect(name).toBe("vs/base/browser/dompurify/dompurify");
      capturedFactory = factory;
    };
    // Evaluate only the extracted AMD module definition in an isolated VM context.
    vm.runInNewContext(moduleSnippet, {
      define: defineStub,
      window,
      self: window,
      globalThis: window,
    });

    expect(typeof capturedFactory).toBe("function");
    const purify = capturedFactory();
    expect(purify.version).toBe(installed.version);
    expect(typeof purify.addHook).toBe("function");
    expect(typeof purify.removeHook).toBe("function");

    const sanitized = purify.sanitize(
      '<img src="x" onerror="alert(1)"><p>safe</p>',
    );
    expect(sanitized).toContain("<p>safe</p>");
    expect(sanitized).not.toContain("onerror");
  });

  it("serves the patched editor.main.js and sanitizer manifest from dev middleware", () => {
    const installed = loadInstalledDomPurify();
    const middlewares = [];
    const plugin = localMonacoPlugin();
    plugin.configureServer({
      config: { base: "/" },
      middlewares: {
        use(fn) {
          middlewares.push(fn);
        },
      },
    });
    expect(middlewares).toHaveLength(1);
    const middleware = middlewares[0];

    const runRequest = (url) => {
      const headers = {};
      let statusCode = 200;
      let body = null;
      let nextCalled = false;
      middleware(
        { url },
        {
          set statusCode(code) {
            statusCode = code;
          },
          get statusCode() {
            return statusCode;
          },
          setHeader(key, value) {
            headers[key.toLowerCase()] = value;
          },
          end(chunk) {
            body = chunk;
          },
        },
        () => {
          nextCalled = true;
        },
      );
      return { statusCode, headers, body, nextCalled };
    };

    const editorRes = runRequest("/assets/monaco/vs/editor/editor.main.js");
    expect(editorRes.nextCalled).toBe(false);
    expect(editorRes.statusCode).toBe(200);
    expect(editorRes.headers["content-type"]).toBe("text/javascript");
    const servedText = Buffer.from(editorRes.body).toString("utf8");
    expect(servedText).not.toContain("DOMPurify 3.0.5");
    expect(servedText).toContain(`DOMPurify ${installed.version}`);

    const manifestRes = runRequest("/assets/monaco/sanitizer-manifest.json");
    expect(manifestRes.statusCode).toBe(200);
    expect(JSON.parse(String(manifestRes.body)).sanitizer_version).toBe(
      installed.version,
    );
  });

  it("fails closed when embedded sanitizer markers are missing", () => {
    expect(() =>
      patchMonacoSanitizer("define('other', () => {});", {
        version: "3.5.1",
        source: "module.exports = {};",
      }),
    ).toThrow(/Expected exactly 1 embedded DOMPurify banner/);
  });
});
