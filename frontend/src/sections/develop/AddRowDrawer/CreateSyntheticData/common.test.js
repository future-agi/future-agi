import { describe, expect, it } from "vitest";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  getSyntheticDefaultValues,
  sanitizeSyntheticColumn,
  sanitizeSyntheticConfigPayload,
} from "./common";

describe("getSyntheticDefaultValues", () => {
  it("normalizes canonical snake_case synthetic config responses", () => {
    expect(
      getSyntheticDefaultValues({
        dataset: {
          name: "Synthetic QA",
          description: "Synthetic description",
          objective: "Synthetic objective",
          patterns: "Synthetic pattern",
        },
        kb_id: "kb-snake",
        num_rows: 12,
        columns: [
          {
            name: "answer",
            data_type: "Text",
            description: "Generated answer",
            property: {
              min_length: 4,
              max_length: 20,
            },
          },
        ],
      }),
    ).toEqual({
      name: "Synthetic QA",
      description: "Synthetic description",
      kb_id: "kb-snake",
      useCase: "Synthetic objective",
      pattern: "Synthetic pattern",
      rowNumber: 12,
      columns: [
        {
          name: "answer",
          data_type: "Text",
          description: "Generated answer",
          property: [
            { type: "min_length", value: 4 },
            { type: "max_length", value: 20 },
          ],
        },
      ],
    });
  });

  it("keeps legacy camelCase fallbacks", () => {
    expect(
      getSyntheticDefaultValues({
        dataset: { name: "Legacy", description: "Legacy description" },
        kbId: "kb-camel",
        numRows: 10,
        columns: [{ name: "legacy", dataType: "Text", property: {} }],
      }),
    ).toMatchObject({
      kb_id: "kb-camel",
      rowNumber: 10,
      columns: [{ name: "legacy", data_type: "Text", property: [] }],
    });
  });

  it("strips server-only fields such as id and status from columns", () => {
    const defaults = getSyntheticDefaultValues({
      dataset: { name: "Edited", description: "" },
      num_rows: 10,
      columns: [
        {
          id: "col-1",
          status: "completed",
          name: "prompt",
          data_type: "Text",
          description: "User prompt",
          property: { max_length: 100 },
        },
      ],
    });

    expect(defaults.columns).toEqual([
      {
        name: "prompt",
        data_type: "Text",
        description: "User prompt",
        property: [{ type: "max_length", value: 100 }],
      },
    ]);
  });
});

describe("sanitizeSyntheticColumn", () => {
  it("keeps only API-accepted column fields and strips form/server extras", () => {
    expect(
      sanitizeSyntheticColumn(
        {
          id: "rhf-field-id",
          status: "completed",
          name: "question",
          data_type: "Text",
          description: "Raw",
          property: [],
          extra_key: "drop-me",
        },
        {
          description: "Interpolated",
          property: { min_length: 5 },
          is_new: true,
          skip: true,
        },
      ),
    ).toEqual({
      name: "question",
      data_type: "Text",
      description: "Interpolated",
      property: { min_length: 5 },
      is_new: true,
      skip: true,
    });
  });
});

describe("sanitizeSyntheticConfigPayload", () => {
  it("strips unknown top-level and column fields when building regenerate payload", () => {
    expect(
      sanitizeSyntheticConfigPayload(
        {
          dataset: {
            id: "ds-1",
            status: "failed",
            name: "Support QA",
            description: "Desc",
            objective: "Obj",
            patterns: "Pat",
          },
          num_rows: 20,
          kb_id: "kb-1",
          status: "failed",
          generation_mode: "append_synthetic",
          columns: [
            {
              id: "col-1",
              status: "completed",
              name: "answer",
              data_type: "Text",
              description: "Answer",
              property: {},
            },
          ],
        },
        { regenerate: true },
      ),
    ).toEqual({
      dataset: {
        name: "Support QA",
        description: "Desc",
        objective: "Obj",
        patterns: "Pat",
      },
      num_rows: 20,
      kb_id: "kb-1",
      regenerate: true,
      columns: [
        {
          name: "answer",
          data_type: "Text",
          description: "Answer",
          property: {},
        },
      ],
    });
  });
});

describe("synthetic dataset unknown-field error message handling", () => {
  it("replaces raw Unknown field validation responses with plain-language fallback", () => {
    const error = {
      response: {
        status: 400,
        data: {
          message: "status: Unknown field.",
        },
      },
    };
    const fallback =
      "Could not create synthetic dataset. Check the form and try again.";

    expect(getSafeActionErrorMessage(error, fallback)).toBe(fallback);
  });
});
