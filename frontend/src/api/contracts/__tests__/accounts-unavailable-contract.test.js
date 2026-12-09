import path from "node:path";

import ts from "typescript";
import { expect, it } from "vitest";

it("types both startup and throttle 503s for signup and password reset", () => {
  const fixture = path.resolve(
    "src/api/contracts/__tests__/accounts-unavailable.fixture.ts",
  );
  const program = ts.createProgram([fixture], {
    strict: true,
    noEmit: true,
    types: [],
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
  });
  const source = program.getSourceFile(fixture);
  const diagnostics = program.getSemanticDiagnostics(source);
  const messages = diagnostics.map((diagnostic) =>
    ts.flattenDiagnosticMessageText(diagnostic.messageText, "\n"),
  );
  expect(messages).toEqual([]);
});
