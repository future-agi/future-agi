import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const prefix = "assets/monaco/vs/";
const EDITOR_MAIN_REL = "editor/editor.main.js";
const MIN_DOMPURIFY_VERSION = [3, 4, 17];
const MONACO_DOMPURIFY_START_RE =
  /\/\*!\s*@license\s+DOMPurify\s+[0-9.]+\s*\|[^*]*\*\//g;
const MONACO_DOMPURIFY_END_MARKER =
  'define("vs/base/browser/dompurify/dompurify",function(){return pi})';

// English strings ship in *.nls.js; localized *.nls.<locale>.js packs are only
// loaded when loader.config sets vs/nls availableLanguages, which this app does not.
export function isUnusedMonacoLocaleFile(fileName) {
  return /\.nls\.[^.]+\.js$/.test(fileName);
}

function sha256(content) {
  return crypto.createHash("sha256").update(content).digest("hex");
}

function parseSemver(version) {
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(String(version || "").trim());
  if (!match) {
    throw new Error(`Invalid dompurify version: ${JSON.stringify(version)}`);
  }
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

function isVersionAtLeast(actual, minimum) {
  for (let i = 0; i < 3; i += 1) {
    if (actual[i] !== minimum[i]) {
      return actual[i] > minimum[i];
    }
  }
  return true;
}

function resolvePackageRoot(pkgName) {
  let entryPath;
  try {
    entryPath = require.resolve(pkgName);
  } catch (error) {
    throw new Error(
      `Local Monaco asset generation requires a lockfile-pinned ${pkgName} dependency (${error?.message || error}).`,
      { cause: error },
    );
  }
  let dir = path.dirname(entryPath);
  while (true) {
    const manifestPath = path.join(dir, "package.json");
    if (fs.existsSync(manifestPath)) {
      const pkg = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
      if (pkg.name === pkgName) {
        return { packageRoot: dir, pkg };
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) {
      throw new Error(
        `Could not locate package.json for resolved ${pkgName} entry: ${entryPath}`,
      );
    }
    dir = parent;
  }
}

export function loadInstalledDomPurify() {
  const { packageRoot, pkg } = resolvePackageRoot("dompurify");
  const parsed = parseSemver(pkg.version);
  if (!isVersionAtLeast(parsed, MIN_DOMPURIFY_VERSION)) {
    throw new Error(
      `Installed dompurify ${pkg.version} is older than required ${MIN_DOMPURIFY_VERSION.join(".")}.`,
    );
  }
  const source = fs.readFileSync(
    path.join(packageRoot, "dist/purify.min.js"),
    "utf8",
  );
  const licensePath = path.join(packageRoot, "LICENSE");
  const license = fs.existsSync(licensePath)
    ? fs.readFileSync(licensePath)
    : null;
  return {
    version: pkg.version,
    source,
    license,
  };
}

export function patchMonacoSanitizer(editorMainSource, domPurify) {
  const startMatches = [...editorMainSource.matchAll(MONACO_DOMPURIFY_START_RE)];
  if (startMatches.length !== 1) {
    throw new Error(
      `Expected exactly 1 embedded DOMPurify banner in ${EDITOR_MAIN_REL}, found ${startMatches.length}.`,
    );
  }
  const endIndex = editorMainSource.indexOf(MONACO_DOMPURIFY_END_MARKER);
  if (
    endIndex === -1 ||
    editorMainSource.indexOf(MONACO_DOMPURIFY_END_MARKER, endIndex + 1) !== -1
  ) {
    throw new Error(
      `Expected exactly 1 embedded DOMPurify module definition in ${EDITOR_MAIN_REL}.`,
    );
  }
  const startIndex = startMatches[0].index;
  if (endIndex <= startIndex) {
    throw new Error(
      `Invalid embedded DOMPurify block boundaries in ${EDITOR_MAIN_REL}.`,
    );
  }
  const cleanedPurify = String(domPurify?.source || "")
    .replace(/\n?\/\/#\s*sourceMappingURL=[^\n]*$/, "")
    .trim();
  if (!cleanedPurify) {
    throw new Error("Installed dompurify minified bundle is empty.");
  }
  const replacement =
    'define("vs/base/browser/dompurify/dompurify",function(){' +
    "var module={exports:{}},exports=module.exports,define=void 0;" +
    `(function(){${cleanedPurify}}).call(typeof globalThis<"u"?globalThis:typeof self<"u"?self:this);` +
    "return module.exports})";
  const patched =
    editorMainSource.slice(0, startIndex) +
    replacement +
    editorMainSource.slice(endIndex + MONACO_DOMPURIFY_END_MARKER.length);
  if (patched.includes("DOMPurify 3.0.5")) {
    throw new Error(
      `Patched ${EDITOR_MAIN_REL} still references embedded DOMPurify 3.0.5.`,
    );
  }
  return {
    patched,
    sourceSha256: sha256(editorMainSource),
    domPurifySha256: sha256(domPurify.source),
    patchedSha256: sha256(patched),
  };
}

// @monaco-editor/react does NOT guarantee the editor package is installed.
// Never silently fall back to its CDN. Acquire/lock monaco-editor on the build VM.
function localEditorRoot() {
  let manifest;
  try {
    manifest = require.resolve("monaco-editor/package.json");
  } catch {
    throw new Error(
      "Offline Monaco requires a cloud-installed, lockfile-pinned monaco-editor dependency; CDN fallback is forbidden.",
    );
  }
  return path.join(path.dirname(manifest), "min/vs");
}

function buildPatchedEditorBundle(root) {
  const packageRoot = path.resolve(root, "../..");
  const monacoPkg = JSON.parse(
    fs.readFileSync(path.join(packageRoot, "package.json"), "utf8"),
  );
  const domPurify = loadInstalledDomPurify();
  const editorMainPath = path.join(root, EDITOR_MAIN_REL);
  const editorMainSource = fs.readFileSync(editorMainPath, "utf8");
  const result = patchMonacoSanitizer(editorMainSource, domPurify);
  const manifest = {
    monaco_version: monacoPkg.version,
    sanitizer_version: domPurify.version,
    editor_main_path: `${prefix}${EDITOR_MAIN_REL}`,
    source_sha256: result.sourceSha256,
    dompurify_sha256: result.domPurifySha256,
    patched_sha256: result.patchedSha256,
  };
  return {
    patchedBuffer: Buffer.from(result.patched, "utf8"),
    domPurifyLicense: domPurify.license,
    manifestJson: `${JSON.stringify(manifest, null, 2)}\n`,
  };
}

export function localMonacoPlugin() {
  let command;
  return {
    name: "local-monaco-assets",
    configResolved(config) {
      command = config.command;
    },
    buildStart() {
      if (command !== "build") return;
      const root = localEditorRoot();
      const packageRoot = path.resolve(root, "../..");
      const patchedBundle = buildPatchedEditorBundle(root);
      this.emitFile({
        type: "asset",
        fileName: "assets/licences/monaco-editor.txt",
        source: fs.readFileSync(path.join(packageRoot, "LICENSE")),
      });
      this.emitFile({
        type: "asset",
        fileName: "assets/licences/monaco-third-party.txt",
        source: fs.readFileSync(
          path.join(packageRoot, "ThirdPartyNotices.txt"),
        ),
      });
      if (patchedBundle.domPurifyLicense) {
        this.emitFile({
          type: "asset",
          fileName: "assets/licences/dompurify.txt",
          source: patchedBundle.domPurifyLicense,
        });
      }
      this.emitFile({
        type: "asset",
        fileName: "assets/monaco/package.json",
        source: fs.readFileSync(path.join(packageRoot, "package.json")),
      });
      this.emitFile({
        type: "asset",
        fileName: "assets/monaco/sanitizer-manifest.json",
        source: patchedBundle.manifestJson,
      });
      const emit = (dir) => {
        for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
          const file = path.join(dir, entry.name);
          if (entry.isDirectory()) emit(file);
          else if (entry.isFile() && !isUnusedMonacoLocaleFile(entry.name)) {
            const rel = path.relative(root, file).split(path.sep).join("/");
            this.emitFile({
              type: "asset",
              fileName: prefix + rel,
              source:
                rel === EDITOR_MAIN_REL
                  ? patchedBundle.patchedBuffer
                  : fs.readFileSync(file),
            });
          }
        }
      };
      emit(root);
    },
    configureServer(server) {
      const root = localEditorRoot();
      const patchedBundle = buildPatchedEditorBundle(root);
      server.middlewares.use((req, res, next) => {
        const pathname = new URL(req.url, "http://localhost").pathname;
        const base = server.config.base.replace(/\/$/, "");
        const manifestRoute = `${base}/assets/monaco/sanitizer-manifest.json`;
        if (pathname === manifestRoute) {
          res.setHeader("Content-Type", "application/json");
          res.end(patchedBundle.manifestJson);
          return;
        }
        const route = `${base}/${prefix}`;
        if (!pathname.startsWith(route)) return next();
        const relPath = pathname.slice(route.length);
        const file = path.resolve(root, relPath);
        if (
          !file.startsWith(`${root}${path.sep}`) ||
          !fs.existsSync(file) ||
          !fs.statSync(file).isFile()
        ) {
          res.statusCode = 404;
          res.end();
          return;
        }
        const normalizedRel = path
          .relative(root, file)
          .split(path.sep)
          .join("/");
        if (normalizedRel === EDITOR_MAIN_REL) {
          res.setHeader("Content-Type", "text/javascript");
          res.end(patchedBundle.patchedBuffer);
          return;
        }
        const contentTypes = {
          ".js": "text/javascript",
          ".css": "text/css",
          ".ttf": "font/ttf",
          ".svg": "image/svg+xml",
        };
        res.setHeader(
          "Content-Type",
          contentTypes[path.extname(file)] || "application/octet-stream",
        );
        fs.createReadStream(file).pipe(res);
      });
    },
  };
}
