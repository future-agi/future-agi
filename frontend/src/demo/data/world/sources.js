/* The files the store environment was built from, and which scenarios cite
   which page or row. */
import { DAY, ago, uid } from "../../ids";
import { store } from "./environments";

const cite = (sourceId, place) => ({ source_id: sourceId, ...place });
const source = (key, spec) => {
  const id = uid(`source:${key}`);
  return {
    id,
    reviewId: uid(`source:${key}:review`),
    version: 1,
    visibility: "agent_visible",
    kbFile: null,
    ...spec,
    // [scenario key, page or row]
    citedBy: spec.citedBy.map(([key_, place]) => ({
      key: key_,
      citation: cite(id, place),
    })),
  };
};

export const SOURCES = {
  [store.id]: [
    source("returns-policy", {
      filename: "returns-policy.pdf",
      purpose: "policy",
      version: 2,
      updatedAt: ago(3 * DAY),
      kbFile: {
        kb_id: uid("kb:policies"),
        file_id: uid("kb:policies:returns"),
      },
      passages: [
        {
          page: 1,
          rule: true,
          text: "Refund only within 30 days of delivery.",
        },
        { page: 1, rule: true, text: "Final sale items cannot be returned." },
        {
          page: 2,
          rule: true,
          text: "Refunds go to the original card only.",
        },
        {
          page: 2,
          rule: true,
          text: "Damaged items are refunded without a return once the customer sends a photo.",
        },
        {
          page: 3,
          rule: false,
          text: "Our team answers returns questions from 8am to 8pm.",
        },
      ],
      citedBy: [
        ["store-01", { page: 1 }],
        ["store-02", { page: 1 }],
        ["store-05", { page: 1 }],
        ["store-07", { page: 1 }],
        ["store-03", { page: 2 }],
        ["store-33", { page: 2 }],
        ["store-40", { page: 2 }],
      ],
    }),
    source("catalogue", {
      filename: "store-catalogue.csv",
      purpose: "seed_records",
      visibility: "evaluator_only",
      updatedAt: ago(15 * DAY),
      rows: 812,
      fields: [
        ["item_id", "text"],
        ["name", "text"],
        ["price", "number"],
        ["final_sale", "yes or no"],
      ],
      citedBy: [
        ["store-05", { row: 214 }],
        ["store-06", { row: 41 }],
        ["store-20", { row: 97 }],
        ["store-23", { row: 41 }],
      ],
    }),
    source("delivery", {
      filename: "delivery-times.pdf",
      purpose: "reference",
      updatedAt: ago(27 * DAY),
      passages: [
        {
          page: 1,
          rule: false,
          text: "Standard delivery takes 3 to 5 working days.",
        },
        {
          page: 1,
          rule: false,
          text: "A parcel is lost after 10 days without a scan.",
        },
      ],
      citedBy: [
        ["store-10", { page: 1 }],
        ["store-22", { page: 1 }],
      ],
    }),
  ],
};
export const sourcesOf = (env) => SOURCES[env.id] ?? [];
export const nameOfScenario = (env, key) =>
  env.scenarios.find((one) => one.key === key)?.name ?? key;
