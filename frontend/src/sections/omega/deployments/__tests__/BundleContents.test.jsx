import React, { useState } from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { gzip } from "../lib/bundle";
import { writeTar } from "../lib/tar";
import SourceStep from "../new/SourceStep";
import { renderDeployments } from "./helpers";

const PROJECT = {
  "omega.studio.json": JSON.stringify({
    name: "shop",
    entries: [{ id: "greet", module: "./greet.ts" }],
  }),
  "greet.ts": "export default {};",
};

const tarGz = async (files) =>
  new File(
    [
      await gzip(
        writeTar(
          Object.entries(files).map(([path, text]) => ({
            path,
            data: new TextEncoder().encode(text),
            executable: false,
          })),
        ),
      ),
    ],
    "project.tar.gz",
  );

const folder = (files) =>
  Object.entries(files).map(([path, text]) => {
    const file = new File([text], path.split("/").pop());
    Object.defineProperty(file, "webkitRelativePath", {
      value: `shop/${path}`,
    });
    return file;
  });

function Step() {
  const [bundle, setBundle] = useState(null);
  return <SourceStep bundle={bundle} onBundle={setBundle} />;
}

const show = () => renderDeployments(<Step />);
const files = () =>
  screen.findByRole("region", { name: "Files in the bundle" });

describe("What a chosen project holds", () => {
  it("lists every file that is sent, for an archive that goes as it came", async () => {
    show();
    await userEvent.click(screen.getByTestId("source-archive"));
    const many = Object.fromEntries(
      Array.from({ length: 40 }, (_, i) => [`src/part-${i}.ts`, "x"]),
    );
    await userEvent.upload(
      screen.getByTestId("archive-input"),
      await tarGz({ ...PROJECT, ...many }),
    );
    const listed = (await files()).textContent.split("\n");
    expect(listed).toHaveLength(42);
    expect(listed).toContain("src/part-39.ts  1 B");
    expect(screen.queryByTestId("bundle-secrets")).toBeNull();
    expect(screen.queryByTestId("bundle-excluded")).toBeNull();
  });

  it.each([
    ["an archive", "archive", tarGz],
    ["a folder", "folder", folder],
  ])(
    "says that %s goes without its .env and key files, and what to do",
    async (_what, kind, made) => {
      show();
      if (kind === "archive")
        await userEvent.click(screen.getByTestId("source-archive"));
      await userEvent.upload(
        screen.getByTestId(`${kind}-input`),
        await made({ ...PROJECT, ".env": "KEY=x", "certs/server.key": "x" }),
      );
      expect((await files()).textContent).toBe(
        "greet.ts  18 B\nomega.studio.json  64 B",
      );
      expect(screen.getByTestId("bundle-secrets")).toHaveTextContent(
        "Left out, because .env and key files may hold secrets: .env, certs/server.key. Add the values that your project needs under Secrets in the next step; it gets them as environment variables.",
      );
    },
  );
});
