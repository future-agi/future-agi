import React, { useState } from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ScalingControlsSection from "../components/ScalingControlsSection";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { SCALE_CONFLICT_COPY } from "../detail/actions/actionCopy";
import { headerOf } from "../detail/actions/__tests__/actionFixtures";
import { lowerMaximumQuestion } from "../lib/lowerMaximum";
import {
  ID,
  detailView,
  questionIsRead,
  realApi,
  renderDeployments,
} from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.useRealTimers();
});

const refusal = (status, code, message, detail) => [
  status,
  { error: { code, message, ...(detail ? { detail } : {}) } },
];
const HOLDS = { conversations: 28, runs: 22 };
const held = (detail = HOLDS) =>
  refusal(
    409,
    "replicas_hold_conversations",
    "The replicas above 1 keep conversations.",
    detail,
  );
/** What a server says that would take the old maximum again. */
const ALLOWED = [undefined, undefined, { maxReplicas: 10, limitedBy: "plan" }];
const saved = ({ min, max, expectedGeneration }) => [
  200,
  {
    deployment: detailView({
      scale: { min, max, generation: expectedGeneration + 1 },
    }),
  },
];

/** The Settings pane over a server that answers a scaling change with `answer(body, n)`. */
function open(
  answer,
  scale = { min: 0, max: 3, generation: 7 },
  plan = "team",
  limits = undefined,
) {
  const sent = [];
  const { api } = realApi((route, init = {}) => {
    if (route === `/workspace/deployments/${ID}/scaling`) {
      const body = JSON.parse(init.body);
      sent.push({ body, key: headerOf(init, "Idempotency-Key") });
      return answer(body, sent.length);
    }
    return refusal(404, "not_found", "Not found");
  });
  const deployment = detailView({ scale, ...(limits && { limits }) });
  // Reads the deployment again, as the page does every few seconds.
  let read;
  function Page() {
    const [current, setCurrent] = useState(deployment);
    read = setCurrent;
    return <DeploymentEnvSecretsPane deployment={current} plan={plan} />;
  }
  renderDeployments(<Page />, { api });
  return { sent, deployment, read: (next) => read(next) };
}

const typeMaximum = (value) =>
  fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
    target: { value: String(value) },
  });
const save = () => userEvent.click(screen.getByTestId("scaling-save-btn"));
const lower = async (value = 1) => {
  typeMaximum(value);
  await save();
};
const question = () => screen.findByRole("dialog");
/** The question, once a person has had the time to read it. */
const readQuestion = async () => {
  const dialog = await question();
  questionIsRead();
  return dialog;
};

describe("a lower maximum number of replicas", () => {
  it("asks before it closes conversations, with the server's numbers", async () => {
    const { sent } = open(
      (body) => (body.keepConversations ? held() : saved(body)),
      ...ALLOWED,
    );
    await lower();

    const dialog = await readQuestion();
    expect(dialog).toHaveTextContent(
      "Lower the maximum of greeter to 1 replica?",
    );
    expect(dialog).toHaveTextContent(
      "At least 28 conversations and 22 runs were started on replicas that will be switched off, deleted ones included. What is stored there cannot be opened while the maximum is 1. Nothing is deleted: it can be opened again with a maximum of 3, as long as this server allows that many.",
    );
    expect(sent.map((s) => s.body)).toEqual([
      { min: 0, max: 1, expectedGeneration: 7, keepConversations: true },
    ]);
    // A question, not a failure, and nobody else changed the settings.
    expect(screen.queryByTestId("scaling-save-error")).toBeNull();
    expect(screen.queryByText(SCALE_CONFLICT_COPY)).toBeNull();

    await userEvent.click(
      within(dialog).getByRole("button", { name: "Lower the maximum" }),
    );
    await screen.findByText("Scaling settings saved.");
    expect(sent).toHaveLength(2);
    expect(sent[1].body).toEqual({ min: 0, max: 1, expectedGeneration: 7 });
    expect(sent[1].key).not.toBe(sent[0].key);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(1);
  });

  it("changes nothing after Cancel, and asks the server again the next time", async () => {
    const { sent } = open(
      (_, n) => (n === 1 ? held() : held({ conversations: 0, runs: 1 })),
      ...ALLOWED,
    );
    await lower();
    const cancel = within(await question()).getByRole("button", {
      name: "Cancel",
    });
    await userEvent.click(cancel);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent).toHaveLength(1);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(1);
    expect(screen.queryByTestId("scaling-save-error")).toBeNull();

    await save();
    expect(await question()).toHaveTextContent(
      "At least 1 run was started on replicas that will be switched off, deleted ones included. What is stored there cannot be opened while the maximum is 1. Nothing is deleted: it can be opened again with a maximum of 3, as long as this server allows that many.",
    );
    expect(sent[1].body.keepConversations).toBe(true);
    expect(sent[1].key).not.toBe(sent[0].key);
  });

  it("sends the answer once when its button is pressed twice", async () => {
    const { sent } = open((body) =>
      body.keepConversations ? held() : saved(body),
    );
    await lower();
    const yes = within(await readQuestion()).getByRole("button", {
      name: "Lower the maximum",
    });
    await userEvent.dblClick(yes);
    await screen.findByText("Scaling settings saved.");
    expect(sent).toHaveLength(2);
  });

  it("takes the second half of a double click on Save for no answer", async () => {
    const { sent } = open((body) =>
      body.keepConversations ? held() : saved(body),
    );
    await lower();
    // The question can come up right under the pointer.
    fireEvent.click(
      within(await question()).getByRole("button", {
        name: "Lower the maximum",
      }),
    );
    expect(sent).toHaveLength(1);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("promises no way back to a maximum that the server does not allow any more", async () => {
    const cap = 2;
    const kept = 5;
    // The page may read another plan than the server counts with.
    open(() => held(), { min: 0, max: kept, generation: 7 }, "enterprise", {
      maxReplicas: cap,
      limitedBy: "plan",
    });
    typeMaximum(1);
    const closed = `This deployment may have at most ${cap} replicas now, so the maximum cannot be set back to ${kept} afterwards`;
    expect(screen.getByTestId("scaling-lower-note")).toHaveTextContent(
      `Replicas above 1 will be switched off. Conversations and runs stored on them cannot be opened while they are off. ${closed}.`,
    );
    await save();
    const dialog = await question();
    expect(dialog).toHaveTextContent(
      `What is stored there cannot be opened while the maximum is 1. Nothing is deleted. ${closed}: what is stored on replicas above ${cap} cannot be opened again until that changes.`,
    );
    expect(dialog).not.toHaveTextContent("can be opened again");
  });

  it.each([
    ["the plan could not be read", null],
    ["only the page's own reading of the plan says so", "free"],
  ])("promises no way back, and closes none, when %s", async (_, plan) => {
    open(() => held(), { min: 0, max: 5, generation: 7 }, plan);
    typeMaximum(1);
    expect(screen.getByTestId("scaling-lower-note").textContent).toBe(
      "Replicas above 1 will be switched off. Conversations and runs stored on them cannot be opened while they are off.",
    );
    await save();
    const dialog = await question();
    expect(dialog).toHaveTextContent(
      "What is stored there cannot be opened while the maximum is 1. Nothing is deleted.",
    );
    expect(dialog).not.toHaveTextContent(/opened again|allow/);
  });

  it("sends nothing when the button is pressed while the question fades out after Cancel", async () => {
    const { sent } = open(() => held());
    await lower();
    const dialog = await readQuestion();
    const yes = within(dialog).getByRole("button", {
      name: "Lower the maximum",
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    fireEvent.click(yes);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent).toHaveLength(1);
  });

  it("does not ask when nothing is stored there", async () => {
    const { sent } = open((body) => saved(body));
    await lower();
    await screen.findByText("Scaling settings saved.");
    expect(sent).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("asks nothing of the server for a higher maximum or another minimum", async () => {
    const { sent } = open((body) => saved(body));
    await lower(4);
    await screen.findByText("Scaling settings saved.");
    fireEvent.change(screen.getByTestId("scaling-min-replicas"), {
      target: { value: "1" },
    });
    await save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent.map((s) => s.body)).toEqual([
      { min: 0, max: 4, expectedGeneration: 7 },
      { min: 1, max: 4, expectedGeneration: 8 },
    ]);
  });

  it("still saves on a server that does not know the question", async () => {
    const { sent } = open((body) =>
      body.keepConversations
        ? refusal(400, "validation", "Scaling requires only min and max.")
        : saved(body),
    );
    await lower(2);
    await screen.findByText("Scaling settings saved.");
    expect(sent.map((s) => s.body)).toEqual([
      { min: 0, max: 2, expectedGeneration: 7, keepConversations: true },
      { min: 0, max: 2, expectedGeneration: 7 },
    ]);
    expect(sent[1].key).not.toBe(sent[0].key);
    expect(screen.queryByTestId("scaling-save-error")).toBeNull();
  });

  it("shows any other refusal and does not try again without the question", async () => {
    const { sent } = open(() =>
      refusal(409, "scale_conflict", "Generation mismatch"),
    );
    await lower();
    expect(await screen.findByTestId("scaling-save-error")).toHaveTextContent(
      SCALE_CONFLICT_COPY,
    );
    expect(sent).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says when the change fails after a yes", async () => {
    open((body) =>
      body.keepConversations
        ? held()
        : refusal(409, "scale_conflict", "Generation mismatch"),
    );
    await lower();
    await userEvent.click(
      within(await readQuestion()).getByRole("button", {
        name: "Lower the maximum",
      }),
    );
    expect(await screen.findByTestId("scaling-save-error")).toHaveTextContent(
      SCALE_CONFLICT_COPY,
    );
  });

  it("keeps the typed number when the deployment is read again", async () => {
    const { deployment, read } = open((body) => saved(body));
    typeMaximum(2);
    act(() =>
      read({
        ...deployment,
        scale: { ...deployment.scale },
        message: "Revision 2 is live and answered a call.",
      }),
    );
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(2);
    // Somebody else changed the numbers: those are shown.
    act(() =>
      read({ ...deployment, scale: { min: 0, max: 5, generation: 8 } }),
    );
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(5);
  });
});

describe("the request", () => {
  it("carries the question only when it is asked for", async () => {
    const bodies = [];
    const { api } = realApi((_route, init) => {
      bodies.push(JSON.parse(init.body));
      return saved(bodies.at(-1));
    });
    const change = { min: 0, max: 1, expectedGeneration: 7 };
    for (const keepConversations of [true, false, "yes", undefined])
      await api.updateScaling(
        ID,
        { ...change, keepConversations },
        { idempotencyKey: "k" },
      );
    expect(bodies).toEqual([
      { ...change, keepConversations: true },
      change,
      change,
      change,
    ]);
  });
});

describe("the words of the question", () => {
  const words = (detail, to = 1) =>
    lowerMaximumQuestion({ name: "greeter", from: 3, to, detail });

  it("leaves out what is not there and never shows a number it did not get", () => {
    expect(words({ conversations: 1, runs: 0 }).description).toMatch(
      /^At least 1 conversation was started .* Nothing is deleted\.$/,
    );
    expect(words({ conversations: 1, runs: 1 }).description).toMatch(
      /^At least 1 conversation and 1 run were started .* What is stored there cannot/,
    );
    for (const detail of [undefined, null, {}, { conversations: "many" }])
      expect(words(detail).description).toMatch(
        /^Conversations and runs may be stored .* Nothing is deleted\.$/,
      );
    expect(words(HOLDS, 2).title).toBe(
      "Lower the maximum of greeter to 2 replicas?",
    );
  });
});

describe("the way back", () => {
  const words = (replicaCap, detail = HOLDS) =>
    lowerMaximumQuestion({
      name: "greeter",
      from: 3,
      to: 1,
      detail,
      replicaCap,
    }).description;

  it("is open while what is allowed is as high as before, or higher", () => {
    for (const cap of [3, 10, "unlimited", Infinity])
      expect(words({ cap, from: "plan" })).toMatch(
        /it can be opened again with a maximum of 3, as long as your plan and this server allow that many\.$/,
      );
  });

  it("is not promised without a known limit, or without the server's numbers", () => {
    const open = { cap: 3, from: "server" };
    expect(words(open)).toMatch(
      /it can be opened again with a maximum of 3, as long as this server allows that many\.$/,
    );
    for (const nothingKnown of [undefined, null, { cap: null, from: null }])
      expect(words(nothingKnown)).toMatch(
        /cannot be opened while the maximum is 1\. Nothing is deleted\.$/,
      );
    for (const detail of [
      undefined,
      { conversations: null, runs: 22 },
      { conversations: 28, runs: null },
    ])
      expect(words(open, detail ?? null)).toBe(
        "Conversations and runs may be stored on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted.",
      );
  });

  it("is closed by the plan or by the server, also when nothing is stored", () => {
    expect(words({ cap: 1, from: "server" })).toMatch(
      /Nothing is deleted\. This server allows at most 1 replica now, so the maximum cannot be set back to 3 afterwards: what is stored on replicas above 1 cannot be opened again until that changes\.$/,
    );
    expect(words({ cap: 2, from: "deployment" })).toContain(
      "This deployment may have at most 2 replicas now, so the maximum cannot be set back to 3 afterwards",
    );
    expect(
      words({ cap: 2, from: "plan" }, { conversations: 0, runs: 0, calls: 1 }),
    ).toBe(
      "Replicas above 1 will be switched off. Your plan allows at most 2 replicas now, so the maximum cannot be set back to 3 afterwards. 1 call is being answered there now and can be cut off.",
    );
  });
});

describe("calls that are being answered on those replicas", () => {
  const words = (detail) =>
    lowerMaximumQuestion({ name: "greeter", from: 3, to: 1, detail })
      .description;

  it("says that they can be cut off, after what can be opened again", () => {
    expect(words({ ...HOLDS, calls: 2 })).toMatch(
      /^At least 28 conversations and 22 runs were started .* Nothing is deleted\. 2 calls are being answered there now and can be cut off\.$/,
    );
    expect(words({ ...HOLDS, calls: 0 })).not.toMatch(/call/);
  });

  it("does not speak of conversations when only a call is there", () => {
    expect(words({ conversations: 0, runs: 0, calls: 1 })).toBe(
      "Replicas above 1 will be switched off. 1 call is being answered there now and can be cut off.",
    );
  });

  it("claims nothing the server does not know", () => {
    expect(words({ conversations: 0, runs: 0, calls: null })).toBe(
      "Replicas above 1 will be switched off. Calls that are being answered there now can be cut off.",
    );
    expect(words({ conversations: null, runs: null, calls: 0 })).toBe(
      "Conversations and runs may be stored on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted.",
    );
  });
});

describe("what replicas keep, in the scaling card", () => {
  const card = (maxReplicas, savedMaximum) =>
    renderDeployments(
      <ScalingControlsSection
        value={{ minReplicas: 0, maxReplicas }}
        onChange={() => {}}
        limit={10}
        grandfatheredMaxReplicas={savedMaximum}
      />,
    );

  it("says what a lower maximum switches off, also in the form for a new version", () => {
    card(2, 3);
    expect(screen.getByTestId("scaling-lower-note")).toHaveTextContent(
      "Replicas above 2 will be switched off. Conversations and runs stored on them cannot be opened while they are off.",
    );
  });

  it.each([
    [3, 3],
    [4, 3],
    [2, undefined],
    [NaN, 3],
  ])(
    "says nothing about it for a maximum of %s with %s saved",
    (max, before) => {
      card(max, before);
      expect(screen.queryByTestId("scaling-lower-note")).toBeNull();
    },
  );

  it("says that replicas do not share a disk, once there can be two", () => {
    card(2);
    expect(screen.getByTestId("scaling-own-disk-note")).toHaveTextContent(
      "Each replica has its own disk. For notes or files that all replicas must see, use a shared store or set the maximum to 1.",
    );
  });

  it("does not say it for one replica", () => {
    card(1);
    expect(screen.queryByTestId("scaling-own-disk-note")).toBeNull();
  });
});
