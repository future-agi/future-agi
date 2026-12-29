import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import RerunScopeField from "../RerunScopeField";
import {
  EDIT_RUN_PROMPT_BODY,
  EXPRESSION_COLUMN_BODY,
  RERUN_EVERY_ROW_LINE,
  RERUN_OPERATION_BODY,
  rerunScopeSupported,
  withRerunScope,
} from "../rerunScope";

const SWAGGER = JSON.parse(
  readFileSync(
    resolve(process.cwd(), "../api_contracts/openapi/swagger.json"),
    "utf8",
  ),
);

const definitions = [
  RERUN_OPERATION_BODY,
  EXPRESSION_COLUMN_BODY,
  EDIT_RUN_PROMPT_BODY,
];
const scopes = [
  ["all", "Re-run all rows"],
  ["changed", "Only rows whose inputs changed"],
  ["failed", "Only failed cells"],
];

const bodies = {
  [RERUN_OPERATION_BODY]: {
    operation_type: "api_call",
    config: { url: "https://example.com", method: "GET" },
  },
  [EXPRESSION_COLUMN_BODY]: {
    name: "Derived",
    expression: "score > 0.5",
    column_id: "col-1",
  },
  [EDIT_RUN_PROMPT_BODY]: {
    dataset_id: "dataset",
    column_id: "output",
    name: "Answer",
    config: { messages: [{ role: "user", content: "{{input}}" }] },
  },
};

describe("selective rerun contracts", () => {
  it.each(definitions)(
    "%s matches whether the checked-in OpenAPI contract declares scope",
    (definition) => {
      const serverDeclaresScope = Boolean(
        SWAGGER.definitions?.[definition]?.properties?.scope,
      );
      expect(rerunScopeSupported(definition)).toBe(serverDeclaresScope);
    },
  );

  it.each(definitions)(
    "%s omits scope when the backend contract does not declare it (prevents HTTP 400)",
    (definition) => {
      const serverDeclaresScope = Boolean(
        SWAGGER.definitions?.[definition]?.properties?.scope,
      );
      const body = Object.freeze(bodies[definition]);
      for (const [scope] of scopes) {
        const result = withRerunScope(body, scope, definition);
        if (serverDeclaresScope) {
          expect(result).toEqual({ ...body, scope });
        } else {
          expect(result).toBe(body);
          expect(result).not.toHaveProperty("scope");
        }
      }
    },
  );

  it.each(definitions)(
    "%s attaches scope when a contract explicitly supports it",
    (definition) => {
      const body = Object.freeze(bodies[definition]);
      for (const [scope] of scopes) {
        const result = withRerunScope(body, scope, definition, definitions);
        expect(result).toEqual({ ...body, scope });
        expect(result).not.toBe(body);
        expect(result.config).toBe(body.config);
        expect(body).not.toHaveProperty("scope");
      }
    },
  );

  it("does not attach a scope to a body whose contract lacks it", () => {
    const body = { dataset_id: "id" };
    expect(rerunScopeSupported("ExtractJsonColumnRequest", definitions)).toBe(
      false,
    );
    expect(
      withRerunScope(body, "failed", "ExtractJsonColumnRequest", definitions),
    ).toBe(body);
  });

  it.each([undefined, null, ""])(
    "keeps the original body when scope is %s",
    (scope) => {
      for (const definition of definitions) {
        const body = bodies[definition];
        expect(withRerunScope(body, scope, definition, definitions)).toBe(body);
      }
    },
  );

  it("renders the all-rows explanation when the live contract does not accept scope", () => {
    const onChange = vi.fn();
    render(
      <RerunScopeField
        value="all"
        onChange={onChange}
        definition={RERUN_OPERATION_BODY}
      />,
    );
    const serverDeclaresScope = Boolean(
      SWAGGER.definitions?.[RERUN_OPERATION_BODY]?.properties?.scope,
    );
    if (serverDeclaresScope) {
      expect(
        screen.getByRole("radiogroup", { name: "Rows to re-run on save" }),
      ).toBeInTheDocument();
      fireEvent.click(
        screen.getByRole("radio", { name: "Only failed cells", exact: true }),
      );
      expect(onChange).toHaveBeenLastCalledWith("failed");
      expect(
        screen.queryByRole("radio", {
          name: "Only rows whose inputs changed",
          exact: true,
        }),
      ).not.toBeInTheDocument();
    } else {
      expect(screen.getByTestId("rerun-scope-line")).toHaveTextContent(
        RERUN_EVERY_ROW_LINE,
      );
      expect(screen.queryAllByRole("radio")).toHaveLength(0);
    }
  });

  it("renders all three scope options including changed for ExpressionColumnRequest", () => {
    const onChange = vi.fn();
    render(
      <RerunScopeField
        value="changed"
        onChange={onChange}
        definition={EXPRESSION_COLUMN_BODY}
      />,
    );
    const changedRadio = screen.getByRole("radio", {
      name: "Only rows whose inputs changed",
      exact: true,
    });
    expect(changedRadio).toBeChecked();
    expect(
      screen.getByRole("radio", { name: "Re-run all rows", exact: true }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Only failed cells", exact: true }),
    ).toBeInTheDocument();
  });

  it("offers all three scopes when editing a Run Prompt column", () => {
    expect(
      SWAGGER.definitions?.[EDIT_RUN_PROMPT_BODY]?.properties?.scope?.enum,
    ).toEqual(["all", "changed", "failed"]);
    const onChange = vi.fn();
    render(
      <RerunScopeField
        value="all"
        onChange={onChange}
        definition={EDIT_RUN_PROMPT_BODY}
      />,
    );
    expect(screen.queryByTestId("rerun-scope-line")).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("radio", {
        name: "Only rows whose inputs changed",
        exact: true,
      }),
    );
    expect(onChange).toHaveBeenLastCalledWith("changed");
    expect(
      screen.getByRole("radio", { name: "Re-run all rows", exact: true }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Only failed cells", exact: true }),
    ).toBeInTheDocument();
  });
});
