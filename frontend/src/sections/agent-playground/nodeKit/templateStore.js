import { create } from "src/utils/zustand";

/**
 * The last node-templates list the server returned. Filled by the
 * node-templates query; read synchronously by the store, payload builders and
 * canvas so none of them needs a query client. Reset on logout like every
 * store made through src/utils/zustand.
 */
export const useNodeTemplateStore = create((set) => ({
  templates: [],
  loaded: false,
  setTemplates: (templates) =>
    set({ templates: Array.isArray(templates) ? templates : [], loaded: true }),
}));

export const setNodeTemplates = (templates) =>
  useNodeTemplateStore.getState().setTemplates(templates);

/** The template named `name`, or undefined. */
export const getNodeTemplate = (name) =>
  useNodeTemplateStore.getState().templates.find((t) => t?.name === name);
