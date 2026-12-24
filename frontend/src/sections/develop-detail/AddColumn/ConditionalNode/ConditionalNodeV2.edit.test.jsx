import { describe, expect, it } from "vitest";
import {
  _transformDynamicColumnConfig,
  getConditionalNodeDefaultValues,
  resolveRunPromptBranchConfig,
} from "./common";

const allColumns = [
  { headerName: "prompt_input", field: "col_1" },
  { headerName: "category", field: "col_2" },
];

describe("conditional column edit config preservation", () => {
  it("resolves run_prompt_config from both snake_case backend payloads and camelCase session payloads", () => {
    const snake = {
      model: "gpt-4o-mini",
      run_prompt_config: {
        providers: "openai",
        model_type: "LLM",
        temperature: 0.2,
      },
      response_format: "json_object",
    };
    const camel = {
      model: "claude-3-7-sonnet",
      runPromptConfig: {
        providers: "anthropic",
        modelType: "LLM",
        temperature: 0.7,
      },
      responseFormat: "json_object",
    };

    expect(resolveRunPromptBranchConfig(snake)).toEqual(snake.run_prompt_config);
    expect(resolveRunPromptBranchConfig(camel)).toEqual(camel.runPromptConfig);
    expect(resolveRunPromptBranchConfig(null)).toBeNull();

    const transformedSnake = _transformDynamicColumnConfig(
      "run_prompt",
      snake,
      allColumns,
    );
    expect(transformedSnake.model).toBe("gpt-4o-mini");
    expect(transformedSnake.runPromptConfig).toEqual(snake.run_prompt_config);
    expect(transformedSnake.run_prompt_config).toEqual(snake.run_prompt_config);
    expect(transformedSnake.response_format).toBe("json_object");

    const transformedCamel = _transformDynamicColumnConfig(
      "run_prompt",
      camel,
      allColumns,
    );
    expect(transformedCamel.run_prompt_config).toEqual(camel.runPromptConfig);
    expect(transformedCamel.response_format).toBe("json_object");
  });

  it("preserves flat backend api_call branch fields on edit without wiping url or body", () => {
    const savedFlatApiCall = {
      url: "https://api.example.com/{{col_1}}",
      method: "POST",
      body: { text: "{{col_1}}" },
      params: { q: { value: "{{col_2}}", type: "Variable" } },
      headers: { Authorization: { value: "Bearer tok", type: "Static" } },
      concurrency: 3,
    };

    const transformed = _transformDynamicColumnConfig(
      "api_call",
      savedFlatApiCall,
      allColumns,
    );

    expect(transformed.concurrency).toBe(3);
    expect(transformed.config.url).toBe(
      "https://api.example.com/{{prompt_input}}",
    );
    expect(transformed.config.method).toBe("POST");
    expect(transformed.config.body).toContain("{{prompt_input}}");
    expect(transformed.config.params).toHaveLength(1);
    expect(transformed.config.headers).toHaveLength(1);
  });

  it("preserves branch column_id, language_model_id, and model across conditional edit defaults", () => {
    const saved = {
      new_column_name: "routed_output",
      config: [
        {
          branch_type: "if",
          condition: "{{col_2}} == 'support'",
          branch_node_config: {
            type: "run_prompt",
            config: {
              model: "gpt-4o-mini",
              run_prompt_config: { providers: "openai", model_type: "LLM" },
            },
          },
        },
        {
          branch_type: "else",
          condition: "",
          branch_node_config: {
            type: "classification",
            config: {
              column_id: "col_1",
              language_model_id: "gpt-4o",
              labels: ["yes", "no"],
            },
          },
        },
      ],
    };

    const defaults = getConditionalNodeDefaultValues(saved, allColumns);
    expect(defaults.config[0].branchNodeConfig.config.model).toBe(
      "gpt-4o-mini",
    );
    expect(defaults.config[1].branchNodeConfig.config.column_id).toBe("col_1");
    expect(defaults.config[1].branchNodeConfig.config.language_model_id).toBe(
      "gpt-4o",
    );
  });
});
