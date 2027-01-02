import { describe, expect, it } from "vitest";

import {
  BundleError,
  bundleFolder,
  compareBundlePaths,
  deploymentNameFrom,
  exclusionFor,
  gunzip,
  gzip,
  LANGGRAPH_PROJECT_FILE,
  readBundleArchive,
  readBytes,
  readLangGraphConfig,
  sha256Hex,
} from "../lib/bundle";
import { readTarMembers, splitTarPath, writeTar } from "../lib/tar";
import fixture from "./fixtures/serve-fixture.json";

// Files as a folder picker hands them over: webkitRelativePath starts with
// the picked folder's own name.
function picked(files, folder = "serve-fixture") {
  return Object.entries(files).map(([path, text]) => {
    const file = new File([text], path.split("/").pop());
    Object.defineProperty(file, "webkitRelativePath", {
      value: `${folder}/${path}`,
    });
    return file;
  });
}

const fromBase64 = (text) =>
  Uint8Array.from(atob(text), (c) => c.charCodeAt(0));

describe("browser bundle of a project folder", () => {
  it("writes the same tar as `omega deploy` for the same files (contentSha256 matches the CLI's)", async () => {
    // Reverse the pick order: the bundler must sort, not trust the picker.
    const files = Object.fromEntries(Object.entries(fixture.files).reverse());
    const bundle = await bundleFolder(picked(files));
    expect(bundle.contentSha256).toBe(fixture.cli.contentSha256);
    expect(bundle.files.map((f) => f.path)).toEqual([
      "entries/env-probe.ts",
      "entries/greet.ts",
      "entries/wait.ts",
      "omega.studio.json",
    ]);
    // The gzip bytes are ours; the digest and size describe exactly them.
    expect(bundle.sha256).toBe(await sha256Hex(bundle.archive));
    expect(bundle.size).toBe(bundle.archive.length);
    expect(await sha256Hex(await gunzip(bundle.archive))).toBe(
      fixture.cli.contentSha256,
    );
    expect(bundle.manifest.name).toBe("serve-fixture");
    expect(bundle.manifest.entries.map((e) => e.id)).toEqual([
      "greet",
      "env-probe",
      "wait",
    ]);
  });

  it("leaves out what the CLI leaves out and lists it", async () => {
    const bundle = await bundleFolder(
      picked({
        ...fixture.files,
        ".env": "SECRET=1",
        ".env.example": "SECRET=",
        "node_modules/x/index.js": "x",
        ".omega/state.json": "{}",
        "certs/server.pem": "pem",
        ".DS_Store": "",
      }),
    );
    expect(bundle.contentSha256).not.toBe(fixture.cli.contentSha256);
    expect(bundle.files.map((f) => f.path)).toContain(".env.example");
    expect(bundle.excluded).toEqual([
      { path: ".DS_Store", reason: "system file" },
      { path: ".env", reason: "may hold secrets" },
      { path: ".omega/state.json", reason: "local state" },
      { path: "certs/server.pem", reason: "may hold secrets" },
      { path: "node_modules/x/index.js", reason: "dependencies" },
    ]);
  });

  it("refuses a folder without omega.studio.json at its top level", async () => {
    const nested = Object.fromEntries(
      Object.entries(fixture.files).map(([p, t]) => [`inner/${p}`, t]),
    );
    await expect(bundleFolder(picked(nested))).rejects.toThrow(
      /no omega\.studio\.json, .* at its top level/,
    );
  });

  it("refuses a manifest that lists no entries", async () => {
    await expect(
      bundleFolder(
        picked({ "omega.studio.json": '{"name":"x","entries":[]}' }),
      ),
    ).rejects.toThrow(BundleError);
  });
});

describe("a bundle written by `omega deploy bundle --out`", () => {
  it("is sent byte for byte with the CLI's own digests", async () => {
    const bytes = fromBase64(fixture.cli.archiveBase64);
    const bundle = await readBundleArchive(new File([bytes], "p.tar.gz"));
    expect(bundle.sha256).toBe(fixture.cli.sha256);
    expect(bundle.contentSha256).toBe(fixture.cli.contentSha256);
    expect(bundle.size).toBe(fixture.cli.size);
    expect(bundle.source).toBe("archive");
    expect(bundle.manifest.entries).toHaveLength(3);
  });

  it("refuses a file that is not gzip", async () => {
    await expect(
      readBundleArchive(new File(["not gzip"], "p.tar.gz")),
    ).rejects.toThrow(/not a \.tar\.gz archive/);
  });

  it("says what a file that can't be unpacked is, and what to do", async () => {
    const whole = fromBase64(fixture.cli.archiveBase64);
    const damaged = whole.slice();
    damaged.fill(0xff, 20, 60);
    const pack =
      "Choose the project folder instead, or run this in the folder above it, with your folder's name after -C: tar --exclude=node_modules --exclude=.git -czf project.tar.gz -C project .";
    const again =
      "This .tar.gz is cut off or damaged. Download or pack it again, or choose the project folder instead.";
    for (const [bytes, message] of [
      ["PK\x03\x04 a zip file", `This file is not a .tar.gz archive. ${pack}`],
      ["", `This file is empty. ${pack}`],
      [whole.slice(0, whole.length / 2), again],
      [damaged, again],
    ])
      await expect(
        readBundleArchive(new File([bytes], "p.tar.gz")),
      ).rejects.toThrow(new BundleError(message));
  });
});

describe("the packages that a deploy would install", () => {
  const studio = { "omega.studio.json": '{"name":"desk","entries":[{"id":"order"}]}' };
  it.each([
    [
      "what the project needs to run, without what the server brings along",
      JSON.stringify({
        dependencies: { zod: "^3", "@omega/core": "*" },
        optionalDependencies: { "date-fns": "4.1.0", zod: "^3" },
        devDependencies: { typescript: "^5" },
      }),
      ["date-fns", "zod"],
    ],
    ["nothing", '{"type":"module"}', []],
    ["nothing where the file cannot be read", "{", []],
    ["nothing where the list is none", '{"dependencies":["zod"]}', []],
  ])("are %s", async (_name, text, packages) => {
    const bundle = await bundleFolder(
      picked({ ...studio, "package.json": text }, "desk"),
    );
    expect(bundle.packages).toEqual(packages);
    const again = await readBundleArchive(
      new File([bundle.archive], "desk.tar.gz"),
    );
    expect(again.packages).toEqual(packages);
  });
});

// The upstream LangGraph.js template's langgraph.json, byte for byte
// (langchain-ai/new-langgraphjs-project 04905cdec, the OSS adapter's fixture).
const UPSTREAM_LANGGRAPH_JSON = `{
  "node_version": "20",
  "graphs": {
    "agent": "./src/agent/graph.ts:graph"
  },
  "env": ".env",
  "dependencies": ["."],
  "image_distro": "wolfi"
}
`;
const langgraphFiles = {
  "langgraph.json": UPSTREAM_LANGGRAPH_JSON,
  "src/agent/graph.ts": "export const graph = {};\n",
  ".env": "OPENAI_API_KEY=never-bundled\n",
};

describe("a LangGraph.js project (root langgraph.json, no omega.studio.json)", () => {
  it("bundles the folder with its graphs as entries and the folder's name, leaving .env out", async () => {
    const bundle = await bundleFolder(
      picked(langgraphFiles, "new-langgraphjs-project"),
    );
    expect(bundle.manifest).toEqual({
      file: LANGGRAPH_PROJECT_FILE,
      name: "new-langgraphjs-project",
      entries: [{ id: "agent", label: null, kind: "langgraph" }],
    });
    expect(bundle.files.map((f) => f.path)).toEqual([
      "langgraph.json",
      "src/agent/graph.ts",
    ]);
    expect(bundle.excluded).toEqual([
      { path: ".env", reason: "may hold secrets" },
    ]);
    const members = readTarMembers(await gunzip(bundle.archive));
    expect(members.map((m) => m.path)).toEqual([
      "langgraph.json",
      "src/agent/graph.ts",
    ]);
    expect(bundle.contentSha256).toBe(
      await sha256Hex(await gunzip(bundle.archive)),
    );
  });

  it("names a graph by its description when langgraph.json gives one", () => {
    const bytes = new TextEncoder().encode(
      JSON.stringify({
        graphs: { agent: { path: "./a.ts", description: "The agent" } },
      }),
    );
    expect(readLangGraphConfig(bytes).entries).toEqual([
      { id: "agent", label: "The agent", kind: "langgraph" },
    ]);
  });

  it("reads omega.studio.json when a folder has both, as `omega deploy` does", async () => {
    const both = { ...fixture.files, "langgraph.json": "{not json" };
    const bundle = await bundleFolder(picked(both));
    expect(bundle.manifest.file).toBe("omega.studio.json");
    expect(bundle.manifest.entries).toHaveLength(3);
    expect(bundle.files.map((f) => f.path)).toContain("langgraph.json");
  });

  it("refuses a langgraph.json that is not JSON or names no graphs", async () => {
    for (const [text, message] of [
      ["{ nope", "langgraph.json is not valid JSON."],
      ["[]", "langgraph.json names no graphs."],
      ['{"graphs":{}}', "langgraph.json names no graphs."],
      ['{"graphs":["./a.ts:graph"]}', "langgraph.json names no graphs."],
    ]) {
      await expect(
        bundleFolder(picked({ ...langgraphFiles, "langgraph.json": text })),
      ).rejects.toThrow(new BundleError(message));
    }
  });

  it("names every project file it looks for when a folder has none", async () => {
    await expect(
      bundleFolder(picked({ "src/index.ts": "export {};\n" }, "app")),
    ).rejects.toThrow(
      new BundleError(
        "This folder has no omega.studio.json, omega.workflow.json, omega.agent.json or langgraph.json at its top level, so it is not an Omega project. Pick the folder that holds one, or add an omega.studio.json that names a JavaScript or TypeScript entry; the sample project shows one.",
      ),
    );
    await expect(
      bundleFolder(
        picked({ "inner/langgraph.json": UPSTREAM_LANGGRAPH_JSON }, "app"),
      ),
    ).rejects.toThrow(/no omega\.studio\.json, .* at its top level/);
  });

  it("accepts a .tar.gz with langgraph.json at its root, with no name of its own", async () => {
    const enc = new TextEncoder();
    const tar = writeTar([
      {
        path: "langgraph.json",
        data: enc.encode(UPSTREAM_LANGGRAPH_JSON),
        executable: false,
      },
      {
        path: "src/agent/graph.ts",
        data: enc.encode("export const graph = {};\n"),
        executable: false,
      },
    ]);
    const archive = await gzip(tar);
    const bundle = await readBundleArchive(new File([archive], "lg.tar.gz"));
    expect(bundle.manifest).toEqual({
      file: "langgraph.json",
      name: null,
      entries: [{ id: "agent", label: null, kind: "langgraph" }],
    });
    const none = await gzip(
      writeTar([
        { path: "index.ts", data: enc.encode("x"), executable: false },
      ]),
    );
    await expect(
      readBundleArchive(new File([none], "none.tar.gz")),
    ).rejects.toThrow(
      new BundleError(
        "This archive has no omega.studio.json, omega.workflow.json, omega.agent.json or langgraph.json at its root, so it is not an Omega project bundle. Choose the project folder instead, or run this in the folder above it, with your folder's name after -C: tar --exclude=node_modules --exclude=.git -czf project.tar.gz -C project .",
      ),
    );
  });
});

describe("an `omega init` project (no omega.studio.json)", () => {
  const AGENT_JSON = JSON.stringify({ name: "assistant", model: "m" });
  const initFiles = {
    "omega.agent.json": AGENT_JSON,
    "package.json": '{"name":"starter","private":true}',
    "README.md": "# starter\n",
  };

  it("bundles the folder `omega init` writes, with its agent as the entry", async () => {
    const bundle = await bundleFolder(picked(initFiles, "my-starter"));
    expect(bundle.manifest).toEqual({
      file: "omega.agent.json",
      name: "my-starter",
      entries: [{ id: "agent", label: null, kind: "agent" }],
    });
    expect(bundle.files.map((f) => f.path)).toContain("omega.agent.json");
    expect(deploymentNameFrom(bundle.manifest.name)).toBe("my-starter");
  });

  it("lists the workflow before the agent when init wrote both, as `omega dev` does", async () => {
    const bundle = await bundleFolder(
      picked({ ...initFiles, "omega.workflow.json": '{"steps":[]}' }, "x"),
    );
    expect(bundle.manifest.file).toBe("omega.workflow.json");
    expect(bundle.manifest.entries).toEqual([
      { id: "workflow", label: null, kind: "workflow" },
      { id: "agent", label: null, kind: "agent" },
    ]);
  });

  it("reads the init files before langgraph.json and after omega.studio.json", async () => {
    const withGraph = await bundleFolder(
      picked({ ...initFiles, "langgraph.json": UPSTREAM_LANGGRAPH_JSON }, "x"),
    );
    expect(withGraph.manifest.file).toBe("omega.agent.json");
    const withManifest = await bundleFolder(
      picked({
        ...initFiles,
        "omega.studio.json": JSON.stringify({
          name: "studio",
          entries: [{ id: "router", kind: "workflow" }],
        }),
      }),
    );
    expect(withManifest.manifest.file).toBe("omega.studio.json");
    expect(withManifest.manifest.entries.map((e) => e.id)).toEqual(["router"]);
  });

  it("refuses an init file that is not JSON, naming it", async () => {
    await expect(
      bundleFolder(picked({ ...initFiles, "omega.agent.json": "{ nope" })),
    ).rejects.toThrow(new BundleError("omega.agent.json is not valid JSON."));
  });

  it("accepts the .tar.gz `omega deploy bundle` writes for it, with no name of its own", async () => {
    const enc = new TextEncoder();
    const archive = await gzip(
      writeTar(
        Object.entries(initFiles).map(([path, text]) => ({
          path,
          data: enc.encode(text),
          executable: false,
        })),
      ),
    );
    const bundle = await readBundleArchive(
      new File([archive], "starter.tar.gz"),
    );
    expect(bundle.manifest).toEqual({
      file: "omega.agent.json",
      name: null,
      entries: [{ id: "agent", label: null, kind: "agent" }],
    });
  });
});

describe("archives of other tools", () => {
  const enc = new TextEncoder();
  const FILES = {
    "omega.studio.json": JSON.stringify({
      name: "packed",
      entries: [{ id: "greet", module: "./greet.ts" }],
    }),
    "run.sh": "#!/bin/sh\n",
  };
  /** One member as tar writes it: header block, then the padded data. */
  const member = (name, type, text = "", mode = 0o644, more = 0) => {
    const data = enc.encode(text);
    const block = new Uint8Array(512 + Math.ceil(data.length / 512) * 512);
    const put = (value, at) => block.set(enc.encode(value), at);
    put(name, 0);
    put(mode.toString(8).padStart(7, "0"), 100);
    put(data.length.toString(8).padStart(11, "0"), 124);
    block[156] = type.charCodeAt(0);
    put("ustar\0", 257);
    put("00", 263);
    block[482] = more;
    block.fill(0x20, 148, 156);
    const sum = block.subarray(0, 512).reduce((a, b) => a + b, 0);
    put(`${sum.toString(8).padStart(6, "0")}\0 `, 148);
    block.set(data, 512);
    return block;
  };
  const pax = (key, value) => {
    const rest = ` ${key}=${value}\n`;
    let length = rest.length;
    while (`${length}${rest}`.length !== length) {
      length = `${length}${rest}`.length;
    }
    return `${length}${rest}`;
  };
  const pack = async (...members) => {
    const parts = [...members, new Uint8Array(1024)];
    const tar = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let at = 0;
    for (const part of parts) {
      tar.set(part, at);
      at += part.length;
    }
    return new File([await gzip(tar)], "project.tar.gz");
  };
  /** The archive the page must send: the same files, nothing else. */
  const clean = async () =>
    writeTar([
      {
        path: "omega.studio.json",
        data: enc.encode(FILES["omega.studio.json"]),
        executable: false,
      },
      { path: "run.sh", data: enc.encode(FILES["run.sh"]), executable: true },
    ]);
  const project = (prefix = "") => [
    member(`${prefix}omega.studio.json`, "0", FILES["omega.studio.json"]),
    member(`${prefix}run.sh`, "0", FILES["run.sh"], 0o755),
  ];

  it("packs the files of `tar -C project .` again without the ./ folder", async () => {
    const bundle = await readBundleArchive(
      await pack(member("./", "5", "", 0o755), ...project("./")),
    );
    expect(await gunzip(bundle.archive)).toEqual(await clean());
    expect(bundle.files.map((file) => file.path)).toEqual([
      "omega.studio.json",
      "run.sh",
    ]);
    expect(bundle.excluded).toEqual([]);
  });

  it("reads the headers macOS tar and git archive add, and lists the ._ files it leaves out", async () => {
    const bundle = await readBundleArchive(
      await pack(
        member("pax_global_header", "g", pax("comment", "0123abcd")),
        member("./", "5", "", 0o755),
        member("./._run.sh", "0", "attributes"),
        member("PaxHeader/omega", "x", pax("mtime", "1700000000.5")),
        ...project("./"),
      ),
    );
    expect(await gunzip(bundle.archive)).toEqual(await clean());
    expect(bundle.excluded).toEqual([
      { path: "._run.sh", reason: "system file" },
    ]);
  });

  it("leaves out of such an archive what it leaves out of a folder", async () => {
    const bundle = await readBundleArchive(
      await pack(
        member("./", "5", "", 0o755),
        member("./.env", "0", "API_KEY=value"),
        member("./node_modules/.bin/tsc", "2"),
        member("./node_modules/a/index.js", "0", "x"),
        ...project("./"),
      ),
    );
    expect(await gunzip(bundle.archive)).toEqual(await clean());
    expect(bundle.excluded).toEqual([
      { path: ".env", reason: "may hold secrets" },
      { path: "node_modules/a/index.js", reason: "dependencies" },
    ]);
    await expect(
      readBundleArchive(
        await pack(member("./", "5"), ...project("./"), member("./src", "2")),
      ),
    ).rejects.toThrow(/link or special file/);
  });

  it("keeps a long name from a pax or GNU header", async () => {
    const long = `${"deep/".repeat(30)}file.ts`;
    for (const header of [
      member("PaxHeader/file", "x", pax("path", long)),
      member("././@LongLink", "L", `${long}\0`),
    ]) {
      const bundle = await readBundleArchive(
        await pack(...project(), header, member("cut-off", "0", "x")),
      );
      expect(bundle.files.map((file) => file.path)).toContain(long);
    }
  });

  it("reads the long link targets GNU tar writes for a linked node_modules", async () => {
    const link = "node_modules/.pnpm/node_modules/a";
    const target = `../${"deep/".repeat(30)}a\0`;
    const long = `${"deep/".repeat(30)}file.ts`;
    const bundle = await readBundleArchive(
      await pack(
        member("././@LongLink", "K", target),
        member(link, "2"),
        // Both long: the target comes before the name, and does not replace it.
        member("././@LongLink", "K", target),
        member("././@LongLink", "L", `node_modules/${long}\0`),
        member("node_modules/cut-off", "2"),
        member("././@LongLink", "L", `${long}\0`),
        member("././@LongLink", "K", target),
        member("cut-off", "0", "x"),
        ...project(),
      ),
    );
    expect(bundle.files.map((file) => file.path)).toEqual([
      long,
      "omega.studio.json",
      "run.sh",
    ]);
  });

  it("refuses a file stored with holes by its own name, unless it is left out", async () => {
    const sparse = (name) => [
      member(
        "PaxHeader/index.bin",
        "x",
        pax("GNU.sparse.major", "1") +
          pax("GNU.sparse.name", name) +
          pax("GNU.sparse.realsize", "41943045"),
      ),
      member("./data/GNUSparseFile.0/index.bin", "0", "a map and the pieces"),
    ];
    await expect(
      readBundleArchive(
        await pack(...project("./"), ...sparse("./data/index.bin")),
      ),
    ).rejects.toThrow(
      new BundleError(
        '"data/index.bin" is stored in this archive as a file with holes (sparse), which can\'t be read here. Choose the project folder instead of an archive.',
      ),
    );

    const bundle = await readBundleArchive(
      await pack(
        ...sparse("./node_modules/a/index.bin"),
        ...project("./"),
        member("./src.ts", "0", "x"),
      ),
    );
    expect(bundle.files.map((file) => file.path)).toEqual([
      "omega.studio.json",
      "run.sh",
      "src.ts",
    ]);
    expect(bundle.excluded).toEqual([
      { path: "node_modules/a/index.bin", reason: "dependencies" },
    ]);
  });

  it.each([1, 2])(
    "keeps the files after one whose map of holes takes %i extra block(s)",
    async (blocks) => {
      // As GNU tar stores a file with many holes. Its last piece is empty, like
      // the end of an archive.
      const holes = member(
        "./node_modules/.cache/data.mdb",
        "S",
        `${"x".repeat(512)}${"\0".repeat(1024)}`,
        0o644,
        1,
      );
      const maps = Array.from({ length: blocks }, (_, i) => {
        const map = new Uint8Array(512).fill(0x30, 0, 504);
        map[504] = i < blocks - 1 ? 1 : 0;
        return map;
      });
      const bundle = await readBundleArchive(
        await pack(
          ...project("./"),
          holes.subarray(0, 512),
          ...maps,
          holes.subarray(512),
          member("./prompts/rules.md", "0", "Be kind."),
        ),
      );
      expect(bundle.files.map((file) => file.path)).toEqual([
        "omega.studio.json",
        "prompts/rules.md",
        "run.sh",
      ]);
    },
  );

  it("packs the files in the order of a picked folder, whatever the archive had", async () => {
    const bundle = await readBundleArchive(
      await pack(member("./", "5"), ...project("./").reverse()),
    );
    expect(await gunzip(bundle.archive)).toEqual(await clean());
  });

  it.each([
    ["sent as it came", ""],
    ["packed again", "./"],
  ])(
    "goes by the newer copy of a file that was added at the end: %s",
    async (_way, prefix) => {
      // `tar -r` leaves the older copy where it was.
      const newer = JSON.stringify({
        name: "newer",
        entries: [{ id: "reply", module: "./reply.ts" }],
      });
      const file = await pack(
        ...project(prefix),
        member(`${prefix}omega.studio.json`, "0", newer),
      );
      const bundle = await readBundleArchive(file);
      expect(bundle.manifest).toMatchObject({
        name: "newer",
        entries: [{ id: "reply" }],
      });
      expect(bundle.files).toEqual([
        { path: "omega.studio.json", size: newer.length },
        { path: "run.sh", size: FILES["run.sh"].length },
      ]);
      if (prefix === "") expect(bundle.archive).toEqual(await readBytes(file));
      else
        expect(
          readTarMembers(await gunzip(bundle.archive)).map(({ path, data }) => [
            path,
            new TextDecoder().decode(data),
          ]),
        ).toEqual([
          ["omega.studio.json", newer],
          ["run.sh", FILES["run.sh"]],
        ]);
    },
  );

  it("still refuses a path that leaves the project, also from a long-name header", async () => {
    await expect(
      readBundleArchive(await pack(...project(), member("../x", "0", "x"))),
    ).rejects.toThrow(BundleError);
    await expect(
      readBundleArchive(
        await pack(
          ...project(),
          member("PaxHeader/x", "x", pax("path", "a/../../x")),
          member("x", "0", "x"),
        ),
      ),
    ).rejects.toThrow(BundleError);
  });

  it("leaves .env and key files out of an archive that is fine otherwise", async () => {
    const secret = [
      member(".env", "0", "STORE_KEY=not-a-real-key"),
      member("certs/server.key", "0", "not a real key"),
      member("config/.env.production", "0", "x"),
    ];
    const bundle = await readBundleArchive(await pack(...secret, ...project()));
    // The same bundle as without them, so nothing of them is sent.
    expect(await gunzip(bundle.archive)).toEqual(await clean());
    expect(bundle.files.map((file) => file.path)).toEqual([
      "omega.studio.json",
      "run.sh",
    ]);
    expect(bundle.excluded).toEqual([
      { path: ".env", reason: "may hold secrets" },
      { path: "certs/server.key", reason: "may hold secrets" },
      { path: "config/.env.production", reason: "may hold secrets" },
    ]);
  });

  it("leaves only those out: dependencies packed on purpose stay", async () => {
    const packed = [
      member("node_modules/tls/roots.pem", "0", "published"),
      member("node_modules/tls/index.js", "0", "x"),
      member(".env.example", "0", "STORE_KEY="),
    ];
    const file = await pack(...packed, ...project());
    const untouched = await readBundleArchive(file);
    expect(untouched.archive).toEqual(await readBytes(file));
    expect(untouched.files).toHaveLength(5);
    expect(untouched.excluded).toEqual([]);

    const bundle = await readBundleArchive(
      await pack(...packed, member(".env", "0", "x"), ...project()),
    );
    expect(bundle.files.map((item) => item.path)).toEqual([
      ".env.example",
      "node_modules/tls/index.js",
      "node_modules/tls/roots.pem",
      "omega.studio.json",
      "run.sh",
    ]);
    expect(bundle.excluded).toEqual([
      { path: ".env", reason: "may hold secrets" },
    ]);
  });

  it("sends an archive that needs nothing changed as it came", async () => {
    const file = await pack(...project());
    const bundle = await readBundleArchive(file);
    expect(bundle.archive).toEqual(await readBytes(file));
  });

  describe("with the project in one top folder", () => {
    it.each([
      ["project/", []],
      ["./project/", [member("./", "5", "", 0o755)]],
    ])("packs the files of %s again without the folder", async (top, root) => {
      const bundle = await readBundleArchive(
        await pack(...root, member(top, "5", "", 0o755), ...project(top)),
      );
      const tar = await clean();
      expect(await gunzip(bundle.archive)).toEqual(tar);
      expect(bundle.contentSha256).toBe(await sha256Hex(tar));
      expect(bundle.sha256).toBe(await sha256Hex(bundle.archive));
      expect(bundle.size).toBe(bundle.archive.length);
      expect(bundle.files).toEqual([
        { path: "omega.studio.json", size: FILES["omega.studio.json"].length },
        { path: "run.sh", size: FILES["run.sh"].length },
      ]);
      expect(bundle.excluded).toEqual([]);
      expect(bundle.manifest.name).toBe("packed");
    });

    it("leaves out what it leaves out of a folder, by the path in the project", async () => {
      const bundle = await readBundleArchive(
        await pack(
          member("._project", "0", "attributes"),
          member("project/", "5", "", 0o755),
          member("project/.env", "0", "API_KEY=value"),
          member("project/.git/config", "0", "x"),
          member("project/certs/server.key", "0", "not a real key"),
          member("project/node_modules/.bin/tsc", "2"),
          member("project/node_modules/a/index.js", "0", "x"),
          ...project("project/"),
        ),
      );
      expect(await gunzip(bundle.archive)).toEqual(await clean());
      expect(bundle.excluded).toEqual([
        { path: "._project", reason: "system file" },
        { path: ".env", reason: "may hold secrets" },
        { path: ".git/config", reason: "version control" },
        { path: "certs/server.key", reason: "may hold secrets" },
        { path: "node_modules/a/index.js", reason: "dependencies" },
      ]);
    });

    it("leaves dependencies out of a plain archive too", async () => {
      const bundle = await readBundleArchive(
        await pack(
          member("project/node_modules/a/index.js", "0", "x"),
          ...project("project/"),
        ),
      );
      expect(await gunzip(bundle.archive)).toEqual(await clean());
      expect(bundle.excluded).toEqual([
        { path: "node_modules/a/index.js", reason: "dependencies" },
      ]);
    });

    it.each([
      ["omega.workflow.json", '{"steps":[]}', "workflow"],
      ["omega.agent.json", '{"model":"m"}', "agent"],
      ["langgraph.json", UPSTREAM_LANGGRAPH_JSON, "agent"],
    ])("finds %s in the folder", async (file, text, id) => {
      const bundle = await readBundleArchive(
        await pack(member(`project/${file}`, "0", text)),
      );
      expect(bundle.files.map((item) => item.path)).toEqual([file]);
      expect(bundle.manifest).toMatchObject({ file, name: null });
      expect(bundle.manifest.entries.map((entry) => entry.id)).toEqual([id]);
    });

    it("sends an archive with a project file at its root as it came", async () => {
      const file = await pack(...project("example/"), ...project());
      const bundle = await readBundleArchive(file);
      expect(bundle.archive).toEqual(await readBytes(file));
      expect(bundle.files).toHaveLength(4);
    });

    it.each([
      ["two top folders", [...project("one/"), ...project("two/")]],
      [
        "a file next to the folder",
        [...project("project/"), member("README.md", "0", "x")],
      ],
      ["a project file two folders down", project("outer/project/")],
      ["no project file", [member("project/index.ts", "0", "x")]],
      ["only files that are left out", [member("project/.env", "0", "x")]],
    ])("refuses an archive with %s", async (_what, members) => {
      await expect(readBundleArchive(await pack(...members))).rejects.toThrow(
        /^This archive has no omega\.studio\.json, .* at its root/,
      );
    });

    it.each([
      ["a symbolic link", [member("project/src", "2")], /link or special file/],
      ["a hard link", [member("project/src", "1")], /link or special file/],
      [
        "a path that leaves the folder",
        [member("project/../x", "0", "x")],
        /not a plain relative path/,
      ],
      [
        "a file name of more than 100 bytes",
        [
          member("PaxHeader/x", "x", pax("path", `project/${"n".repeat(101)}`)),
          member("project/cut-off", "0", "x"),
        ],
        /too long for a tar header/,
      ],
    ])("still refuses %s", async (_what, members, message) => {
      const reading = readBundleArchive(
        await pack(...project("project/"), ...members),
      );
      await expect(reading).rejects.toThrow(BundleError);
      await expect(reading).rejects.toThrow(message);
    });
  });
});

describe("tar details", () => {
  it("splits long paths into ustar prefix and name", () => {
    const long = `${"d".repeat(120)}/file.ts`;
    expect(splitTarPath(long)).toEqual({
      prefix: "d".repeat(120),
      name: "file.ts",
    });
    expect(() => splitTarPath("../x")).toThrow();
    expect(() => splitTarPath("/abs")).toThrow();
  });

  it("reads back what it writes and refuses links", () => {
    const data = new TextEncoder().encode("hello");
    const tar = writeTar([{ path: "a/b.txt", data, executable: true }]);
    const [member, ...rest] = readTarMembers(tar);
    expect(rest).toEqual([]);
    expect(member.path).toBe("a/b.txt");
    expect(Array.from(member.data)).toEqual(Array.from(data));
    const link = writeTar([
      { path: "l", data: new Uint8Array(), executable: false },
    ]);
    link[156] = 0x32; // "2": symbolic link
    // Recompute the checksum so only the type is wrong.
    link.fill(0x20, 148, 156);
    let sum = 0;
    for (const byte of link.subarray(0, 512)) sum += byte;
    new TextEncoder()
      .encode(`${sum.toString(8).padStart(6, "0")}\0 `)
      .forEach((b, i) => {
        link[148 + i] = b;
      });
    expect(() => readTarMembers(link)).toThrow(/link or special file/);
  });

  it("orders paths like a directory walk", () => {
    const paths = ["b.ts", "a/z.ts", "a.ts", "a/b/c.ts", "A.ts"];
    expect([...paths].sort(compareBundlePaths)).toEqual([
      "A.ts",
      "a/b/c.ts",
      "a/z.ts",
      "a.ts",
      "b.ts",
    ]);
  });

  it("derives the CLI's default deployment name", () => {
    expect(deploymentNameFrom("Serve Fixture!")).toBe("serve-fixture");
    expect(deploymentNameFrom("42 bots")).toBe("bots");
    expect(deploymentNameFrom("")).toBe("omega-project");
    expect(exclusionFor("src/.env.local")).toBe("may hold secrets");
  });
});
