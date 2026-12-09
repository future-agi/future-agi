import { randomBytes } from "node:crypto";
import { setTimeout as pause } from "node:timers/promises";
import { ApiError } from "../../lib/api-client";
import { test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { MockUpstream, syntheticProviderKey } from "../../lib/upstream";
import { areaRecorder, vpLabel, WALK_VIEWPORTS, walkStep } from "./walk-kit";

// Public seed contracts used by the managed comparison and CI-comment flows.
const CREATE_MODEL = "/model-hub/custom_models/create/";
const CREATE_PROMPT = "/model-hub/prompt-templates/create-draft/";
const CREATE_DATASET = "/model-hub/develops/create-dataset-manually/";
const datasetApi = (id: string, action: string) =>
  `/model-hub/develops/${id}/${action}/`;
const promptPage = (id: string) =>
  `/dashboard/workbench/create/${id}?tab=Playground`;
const datasetPage = (id: string) => `/dashboard/develop/${id}?tab=data`;
const UI_TIMEOUT = 30_000;
const VARIABLE = "name";
const FILLED = "Ada";
const OPEN_DRAWER_COPY =
  "Execute your prompt using this dataset to see how it performs";

type Envelope<T> = { result: T };
type Walk = Parameters<Parameters<typeof walkStep>[4]>[0];

async function openDatasetDrawer(w: Walk, captureMenu = false) {
  // DevelopDataRightSection and ActionBar: the compact toolbar can fold Run prompt into More.
  const toolbar = w.page.locator('[data-action-bar="grid"]');
  if (!(await w.wait(toolbar, "dataset actions", UI_TIMEOUT))) return;
  const inline = toolbar.getByRole("button", { name: /^run prompt$/i });
  const openedInline =
    (await inline.isVisible()) &&
    (await w.click(inline, "open Run Prompt from the dataset toolbar"));
  if (!openedInline) {
    if (
      !(await w.click(
        toolbar.getByRole("button", { name: "More actions", exact: true }),
        "open dataset action menu",
      ))
    )
      return;
    if (captureMenu) await w.shot("dataset-action-menu");
    // The disabled row includes its reason, and the same menu has a Run Prompt guide.
    const action = w.page
      .getByRole("menuitem")
      .and(w.page.locator('[data-menu-item="run-prompt"]'));
    if (!(await w.click(action, "open Run Prompt from More actions"))) return;
  }
  const subtitle = w.page.getByText(OPEN_DRAWER_COPY, { exact: true });
  if (await w.wait(subtitle, "dataset Run Prompt drawer", UI_TIMEOUT)) {
    return w.page.locator(".MuiDrawer-paper").filter({ has: subtitle });
  }
}

async function fillVariable(w: Walk) {
  const input = w.page.getByRole("textbox", {
    name: `Value of ${VARIABLE}`,
    exact: true,
  });
  if (!(await w.wait(input, "variable value input", UI_TIMEOUT))) return false;
  await input.fill(FILLED, { timeout: 5_000 });
  // VariableValuesInline commits on Enter, blur, or after a 700 ms debounce.
  await input.press("Enter", { timeout: 5_000 });
  return true;
}

test(
  "PREWALK-E2E-002: record Run Prompt and dataset mapping",
  {
    tag: ["@flow", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "PREWALK-E2E-002",
      area: "ome146-pre",
      userGoal:
        "Run a prompt after supplying a missing value, and find dataset columns and nested paths to use in a prompt.",
      steps: [
        "open Playground",
        "recover a missing variable",
        "run with the value filled",
        "open and close the dataset Run Prompt drawer",
        "find text-column and JSON-path suggestions",
      ],
      browserChecks: [
        "Record-only screenshots and observations at desktop light, phone light, and desktop dark.",
      ],
    }),
  },
  async ({ context, actor }, testInfo) => {
    test.setTimeout(1_200_000);
    const rec = areaRecorder("run-prompt", process.env.E2E_ARM ?? "base");
    const suffix = `${testInfo.workerIndex}-${randomBytes(6).toString("hex")}`;
    const model = `ome146-run-prompt-${suffix}`;
    const mock = new MockUpstream();
    let modelReady = false;
    let modelBackoffUntil = 0;
    let datasetId: string | undefined;

    const seed = async (label: string, operation: () => Promise<void>) => {
      try {
        await operation();
      } catch (error) {
        // Keep API bodies and Playwright request headers out of the UX artifact.
        const detail =
          error instanceof ApiError
            ? `HTTP ${error.status} ${error.path}`
            : error instanceof Error
              ? error.message.split("\n")[0].slice(0, 240)
              : "unknown error";
        rec.issues.push(`Seed ${label}: ${detail}`);
        rec.save();
        if (error instanceof ApiError && error.status === 429)
          await pause(60_000);
      }
      rec.save();
    };

    await seed("scoped mock model", async () => {
      // Register an isolated model with its own mock endpoint (not an org-wide OpenAI credential).
      const { result } = await actor.api.post<
        Envelope<{ data: { id: string } }>
      >(CREATE_MODEL, {
        model_provider: "openai",
        model_name: model,
        input_token_cost: 0,
        output_token_cost: 0,
        config_json: {
          key: syntheticProviderKey([model]),
          api_base: `${mock.baseUrl(model)}/v1`,
        },
      });
      if (!result?.data?.id)
        throw new Error("custom model create returned no id");
      modelReady = true;
      rec.seeds.model = {
        endpoint: CREATE_MODEL,
        id: result.data.id,
        name: model,
        scenario: model,
      };
    });

    const seedPrompt = async (label: string, draft: boolean) => {
      let id: string | undefined;
      await seed(`prompt ${label}`, async () => {
        const { result } = await actor.api.post<
          Envelope<{ root_template: string }>
        >(CREATE_PROMPT, {
          name: `Greeting playground ${label} ${suffix}`,
          is_draft: draft,
          variable_names: { [VARIABLE]: [""] },
          prompt_config: [
            {
              messages: [
                {
                  role: "user",
                  content: [
                    {
                      type: "text",
                      text: `Hello {{${VARIABLE}}}. Return a short greeting.`,
                    },
                  ],
                },
              ],
              configuration: {
                model,
                model_detail: {
                  value: model,
                  model_name: model,
                  providers: "openai",
                  type: "chat",
                  is_available: modelReady,
                },
                template_format: "mustache",
                temperature: 0,
                max_tokens: 128,
                tools: [],
              },
            },
          ],
        });
        if (!result?.root_template)
          throw new Error("prompt create returned no root template id");
        id = result.root_template;
        rec.seeds[`prompt-${label}`] = {
          endpoint: CREATE_PROMPT,
          id,
          draft,
          model,
          variable: VARIABLE,
        };
      });
      return id;
    };

    await seed("named dataset", async () => {
      const { result } = await actor.api.post<Envelope<{ dataset_id: string }>>(
        CREATE_DATASET,
        {
          dataset_name: `Support questions ${suffix}`,
          number_of_rows: 2,
          columns: [
            { name: "question", type: "text", role: "input" },
            { name: "context", type: "json", role: "metadata" },
          ],
        },
      );
      if (!result?.dataset_id) throw new Error("dataset create returned no id");
      datasetId = result.dataset_id;
      rec.seeds.dataset = { endpoint: CREATE_DATASET, id: datasetId };
    });
    const dataset = datasetId;
    if (dataset)
      await seed("dataset rows and context.source", async () => {
        const tablePath = datasetApi(dataset, "get-dataset-table");
        const cellPath = datasetApi(dataset, "update_cell_value");
        const { result } = await actor.api.get<
          Envelope<{
            table: { row_id: string }[];
            column_config: { id: string; name: string }[];
          }>
        >(tablePath, { page_size: 25, current_page_index: 0 });
        const question = result.column_config.find(
          (column) => column.name === "question",
        );
        const context = result.column_config.find(
          (column) => column.name === "context",
        );
        if (
          !question?.id ||
          !context?.id ||
          result.table.length !== 2 ||
          result.table.some((row) => !row.row_id)
        ) {
          throw new Error(
            "dataset table did not return the expected two rows and named columns",
          );
        }
        for (const [index, row] of result.table.entries()) {
          await actor.api.post(cellPath, {
            row_id: row.row_id,
            column_id: question.id,
            new_value:
              index === 0
                ? "How do I update my delivery address?"
                : "Where can I see my invoice?",
          });
          await actor.api.post(cellPath, {
            row_id: row.row_id,
            column_id: context.id,
            new_value: JSON.stringify({
              source: index === 0 ? "shipping guide" : "billing guide",
            }),
          });
        }
        rec.seeds.datasetCells = {
          tablePath,
          cellPath,
          columns: [question.id, context.id],
          rows: result.table.map((row) => row.row_id),
        };
        // This is the read the drawer uses for path suggestions; warm and verify it
        // against the seeded cells so missing fixture data is visible in the facts.
        const schemaPath = `/model-hub/dataset/${dataset}/json-schema/`;
        const schema =
          await actor.api.get<Envelope<Record<string, { keys: string[] }>>>(
            schemaPath,
          );
        if (!schema.result[context.id]?.keys?.includes("source"))
          throw new Error("JSON schema did not return context.source");
        rec.seeds.mappingSchema = {
          endpoint: schemaPath,
          path: "context.source",
        };
      });

    for (const viewport of WALK_VIEWPORTS) {
      // Variable edits autosave. Give each viewport a clean prompt and the output
      // step its own existing draft so it doesn't race creation of a new draft.
      const recoveryId = await seedPrompt(
        `${vpLabel(viewport)}-recovery`,
        false,
      );
      const outputId = await seedPrompt(`${vpLabel(viewport)}-output`, true);
      const openPrompt = async (w: Walk, id: string | undefined) => {
        await w.page.goto(id ? promptPage(id) : "/dashboard/workbench/all", {
          waitUntil: "domcontentloaded",
        });
        if (!id)
          w.note(
            "Prompt seed unavailable; recording the prompts list instead.",
          );
        return Boolean(id);
      };
      const openDataset = async (w: Walk) => {
        await w.page.goto(
          dataset ? datasetPage(dataset) : "/dashboard/develop",
          { waitUntil: "domcontentloaded" },
        );
        if (!dataset)
          w.note(
            "Dataset seed unavailable; recording the datasets list instead.",
          );
        else
          await w.wait(
            w.page.getByRole("columnheader", { name: /^question\b/i }),
            "question column in the dataset grid",
            UI_TIMEOUT,
          );
        return Boolean(dataset);
      };

      await walkStep(
        context,
        rec,
        "01-workbench-landing",
        viewport,
        async (w) => {
          if (await openPrompt(w, recoveryId)) {
            await w.wait(
              w.page.getByTestId("prompt-variables-line"),
              "Playground variables section",
              UI_TIMEOUT,
            );
            await w.wait(
              w.page.getByTestId("run-prompt"),
              "Run Prompt control",
              UI_TIMEOUT,
            );
          }
          await w.shot("landing");
        },
      );

      await walkStep(
        context,
        rec,
        "02-missing-variable",
        viewport,
        async (w) => {
          const run = w.page.getByTestId("run-prompt");
          const missing = w.page.getByRole("alertdialog", {
            name: "Not run yet",
          });
          if (
            !(await openPrompt(w, recoveryId)) ||
            !(await w.wait(
              w.page.getByTestId("prompt-variables-line"),
              "variable UI is loaded",
              UI_TIMEOUT,
            )) ||
            !(await w.click(run, "open missing-variable prompt")) ||
            !(await w.wait(missing, "missing-variable prompt"))
          ) {
            await w.shot("missing-variable-unavailable");
            return;
          }
          await w.shot("missing-variable");
          await w.page.keyboard.press("Escape");
          await w.wait(
            w.page.getByText(/^Not run:.*has no value/),
            "dismissal explains that nothing ran",
            5_000,
          );
          await w.shot("dismissed");
          if (
            (await w.click(run, "reopen missing-variable prompt")) &&
            (await w.click(
              missing.getByRole("button", { name: "Fill it", exact: true }),
              "fill missing variable",
            )) &&
            (await fillVariable(w))
          ) {
            await w.shot("recovery-filled");
          } else {
            await w.shot("recovery-unavailable");
          }
        },
      );

      await walkStep(context, rec, "03-run-output", viewport, async (w) => {
        if (!(await openPrompt(w, outputId)) || !(await fillVariable(w))) {
          await w.shot("output-unavailable");
          return;
        }
        await w.shot("filled-variable");
        if (!modelReady) {
          w.note("Mock model seed unavailable; no inference was attempted.");
          return;
        }
        const remaining = modelBackoffUntil - Date.now();
        if (remaining > 0) await pause(remaining);
        w.page.on("response", (response) => {
          if (
            response.status() === 429 &&
            /\/model-hub\/prompt-templates\/[^/]+\/(?:run_template|get-run-status)\//.test(
              new URL(response.url()).pathname,
            )
          ) {
            modelBackoffUntil = Date.now() + 60_000;
            w.note(
              "Model run endpoint returned HTTP 429; backing off for 60 seconds before another run.",
            );
          }
        });
        if (
          !(await w.click(
            w.page.getByTestId("run-prompt"),
            "run filled prompt",
          ))
        ) {
          await w.shot("output-unavailable");
          return;
        }
        // A text-only result never renders prompt-run-steps (that panel requires a tool call).
        const output = w.page
          .locator(".second-panel pre")
          .filter({ hasText: /\S/ });
        const error = w.page.getByTestId("prompt-run-error");
        const terminal = error.or(output).first();
        if (await w.wait(terminal, "run output or inline error", 60_000)) {
          await w.wait(
            w.page.getByTestId("run-prompt"),
            "Run Prompt returns after generation",
            UI_TIMEOUT,
          );
          await terminal
            .scrollIntoViewIfNeeded({ timeout: 5_000 })
            .catch(() => w.note("Run output could not be scrolled into view."));
        }
        if (await error.isVisible()) {
          const reason = await error.innerText({ timeout: 5_000 });
          if (/\b429\b|rate limit|too many requests/i.test(reason)) {
            modelBackoffUntil = Math.max(
              modelBackoffUntil,
              Date.now() + 60_000,
            );
            w.note(
              "Inline model rate limit; backing off for 60 seconds before another run.",
            );
          }
          await w.shot("run-error");
        } else {
          const text = await output
            .first()
            .textContent({ timeout: 1_000 })
            .catch(() => "");
          w.note(
            /echo:[\s\S]*Hello Ada\./.test(text ?? "")
              ? "Mock output includes the substituted value."
              : "Mock output with the substituted value was not visible.",
          );
          await w.shot("output");
        }
      });

      await walkStep(
        context,
        rec,
        "04-dataset-run-prompt",
        viewport,
        async (w) => {
          const ready = await openDataset(w);
          await w.shot("dataset-landing");
          if (!ready) return;
          const drawer = await openDatasetDrawer(w, true);
          await w.shot(drawer ? "run-prompt-drawer" : "drawer-unavailable");
          if (
            drawer &&
            (await w.click(
              drawer.getByRole("button", {
                name: "Close run prompt",
                exact: true,
              }),
              "close the unchanged drawer",
            ))
          ) {
            await drawer
              .waitFor({ state: "hidden", timeout: 5_000 })
              .catch(() => w.note("Drawer did not close."));
            await w.shot("drawer-closed");
          }
        },
      );

      await walkStep(
        context,
        rec,
        "05-mapping-suggestions",
        viewport,
        async (w) => {
          const drawer = (await openDataset(w))
            ? await openDatasetDrawer(w)
            : undefined;
          if (!drawer) {
            await w.shot("mapping-unavailable");
            return;
          }
          // The heading includes a required asterisk; the user editor's Quill
          // placeholder distinguishes it from the system and offscreen editors.
          const guidance = drawer.getByText(
            "Template for the prompt to be sent to the language model",
            { exact: true },
          );
          if (await w.wait(guidance, "prompt template section", UI_TIMEOUT)) {
            await guidance.scrollIntoViewIfNeeded({ timeout: 5_000 });
          }
          const editor = drawer.locator(
            '.ql-editor[contenteditable="true"][data-placeholder*="access variables"]',
          );
          if (await w.wait(editor, "user prompt editor", UI_TIMEOUT)) {
            await editor.scrollIntoViewIfNeeded({ timeout: 5_000 });
          } else {
            await w.shot("mapping-path-preview");
            return;
          }
          await w.shot("mapping-path-preview");

          // Quill portals its fixed-position list outside the drawer.
          const suggestions = w.page.locator("#quill-mention-list");
          await editor.click({ timeout: 5_000 });
          await editor.pressSequentially("{{que", { timeout: 5_000 });
          const question = suggestions.getByText("question", { exact: true });
          const questionOffered = await w.wait(
            question,
            "suggested question column",
          );
          await w.shot("question-suggestions");
          if (!(
            questionOffered &&
            (await w.click(question, "insert suggested question column"))
          )) {
            await editor.press("ControlOrMeta+a", { timeout: 5_000 });
            await editor.press("Backspace", { timeout: 5_000 });
          }
          await editor.pressSequentially(" {{context.", { timeout: 5_000 });
          await w.wait(
            suggestions.getByText("context.source", { exact: true }),
            "suggested context.source JSON path",
          );
          await w.shot("context-path-suggestions");
        },
      );
    }
  },
);
