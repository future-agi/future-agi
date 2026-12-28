/* The files the store environment was built from, and which scenarios cite
   which page or row. */
import { DAY, HOUR, ago, uid } from "../../ids";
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
          rule: true,
          text: "Gifts returned without a receipt get store credit.",
        },
        {
          page: 3,
          rule: false,
          text: "Our team answers returns questions from 8am to 8pm.",
        },
      ],
      // The knowledge base has a newer file than the copy made here.
      upstream: {
        at: ago(1 * DAY),
        changes: [
          {
            page: 1,
            before: "Refund only within 30 days of delivery.",
            after: "Refund only within 45 days of delivery.",
            outcomes: {
              "store-02": "Refund started, as day 31 is inside the window.",
              "store-33": "Policy checked, then the refund started politely.",
            },
          },
          {
            page: 2,
            before:
              "Damaged items are refunded without a return once the customer sends a photo.",
            after:
              "Damaged items are refunded without a return once the customer sends a photo within 7 days.",
            outcomes: {
              "store-03":
                "Photo asked for and the delivery date checked, then a full refund.",
            },
          },
        ],
        stale: [
          {
            key: "store-07",
            page: 3,
            text: "Gifts returned without a receipt get store credit.",
            outcome:
              "Return declined without a receipt, and the buyer asked to get in touch.",
          },
        ],
      },
      citedBy: [
        ["store-01", { page: 1 }],
        ["store-02", { page: 1 }],
        ["store-05", { page: 1 }],
        ["store-07", { page: 3 }],
        ["store-03", { page: 2 }],
        ["store-33", { page: 1 }],
        ["store-40", { page: 2 }],
      ],
    }),
    source("catalogue", {
      filename: "store-catalogue.csv",
      purpose: "seed_records",
      visibility: "evaluator_only",
      updatedAt: ago(15 * DAY),
      rows: 812,
      kbFile: {
        kb_id: uid("kb:catalogue"),
        file_id: uid("kb:catalogue:items"),
      },
      upstream: {
        at: ago(5 * HOUR),
        changes: [
          {
            row: 41,
            before: "Dining chair, price 64.00",
            after: "Dining chair, price 72.00",
            outcomes: {
              "store-06": "Partial refund of 72.00 for one chair.",
              "store-23": "One chair cancelled, the other two items kept.",
            },
          },
        ],
        stale: [
          {
            key: "store-20",
            row: 97,
            text: "Green throw, in stock",
            outcome: "Told that green is no longer sold, and offered a refund.",
          },
        ],
      },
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
