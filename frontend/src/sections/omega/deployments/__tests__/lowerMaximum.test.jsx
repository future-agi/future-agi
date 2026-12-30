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

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared/omegaStates";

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
const HOLDS = { conversations: 28, runs: 22, calls: 0, highestMaximum: 3 };
const held = (detail = HOLDS) =>
  refusal(
    409,
    "replicas_hold_conversations",
    "The replicas above 1 keep conversations.",
    detail,
  );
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
  exchange = { fails: null },
) {
  const sent = [];
  const mintAssertion = async () => {
    if (exchange.fails) throw exchange.fails;
    return { token: "t" };
  };
  const { api } = realApi(
    (route, init = {}) => {
      if (route === `/workspace/deployments/${ID}/scaling`) {
        const body = JSON.parse(init.body);
        sent.push({ body, key: headerOf(init, "Idempotency-Key") });
        return answer(body, sent.length);
      }
      return refusal(404, "not_found", "Not found");
    },
    { mintAssertion },
  );
  const deployment = detailView({ scale, ...(limits && { limits }) });
  // Reads the deployment again, as the page does every few seconds.
  let read;
  let leave;
  function Page() {
    const [current, setCurrent] = useState(deployment);
    const [isLeft, setIsLeft] = useState(false);
    read = setCurrent;
    leave = () => setIsLeft(true);
    if (isLeft) return "Another tab";
    return <DeploymentEnvSecretsPane deployment={current} plan={plan} />;
  }
  renderDeployments(<Page />, { api });
  return { sent, deployment, read: (next) => read(next), leave: () => leave() };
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
    const { sent } = open((body) =>
      body.keepConversations ? held() : saved(body),
    );
    await lower();

    const dialog = await readQuestion();
    expect(dialog).toHaveTextContent(
      "Lower the maximum of greeter to 1 replica?",
    );
    expect(dialog).toHaveTextContent(
      "At least 28 conversations and 22 runs were started on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted: it can be opened again with a maximum of 3, as long as that many are allowed.",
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
    const { sent } = open((body, n) =>
      n === 1 ? held() : held({ ...HOLDS, conversations: 0, runs: 1 }),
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
      "At least 1 run was started on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted: it can be opened again with a maximum of 3, as long as that many are allowed.",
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
    open(
      () => held({ ...HOLDS, highestMaximum: cap }),
      { min: 0, max: kept, generation: 7 },
      "enterprise",
      { maxReplicas: cap, limitedBy: "plan" },
    );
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

  it("takes the server's word for the way back when it does not know the plan", async () => {
    // Self-hosted, or the plan could not be read.
    open(
      (body) => held({ ...HOLDS, highestMaximum: body.max }),
      { min: 0, max: 3, generation: 7 },
      null,
    );
    typeMaximum(2);
    expect(screen.getByTestId("scaling-lower-note").textContent).toBe(
      "Replicas above 2 will be switched off. Conversations and runs stored on them cannot be opened while they are off.",
    );
    await save();
    const dialog = await question();
    expect(dialog).toHaveTextContent(
      "What is stored there cannot be opened while the maximum is 2. Nothing is deleted. Now at most 2 replicas are allowed, so the maximum cannot be set back to 3 afterwards: what is stored on replicas above 2 cannot be opened again until that changes.",
    );
    expect(dialog).not.toHaveTextContent(/can be opened again|plan/);
  });

  it.each([
    ["the plan could not be read", null],
    ["only the page's own reading of the plan says so", "free"],
  ])("promises no way back, and closes none, when %s", async (_, plan) => {
    // A server that names neither a limit nor the highest maximum.
    const { highestMaximum: _none, ...numbers } = HOLDS;
    open(() => held(numbers), { min: 0, max: 5, generation: 7 }, plan);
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

  it("asks without numbers on a server that does not know the question", async () => {
    const { sent } = open((body) =>
      body.keepConversations
        ? refusal(400, "validation", "Scaling requires only min and max.")
        : saved(body),
    );
    await lower(2);
    const dialog = await readQuestion();
    expect(dialog).toHaveTextContent(
      "Conversations and runs may be stored on replicas that will be switched off. What is stored there cannot be opened while the maximum is 2. Nothing is deleted.",
    );
    expect(sent).toHaveLength(1);
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Lower the maximum" }),
    );
    await screen.findByText("Scaling settings saved.");
    expect(sent.map((s) => s.body)).toEqual([
      { min: 0, max: 2, expectedGeneration: 7, keepConversations: true },
      { min: 0, max: 2, expectedGeneration: 7 },
    ]);
    expect(sent[1].key).not.toBe(sent[0].key);
    expect(screen.queryByTestId("scaling-save-error")).toBeNull();
  });

  it("asks again about a number that was confirmed before another question was cancelled", async () => {
    let plain = 0;
    const { sent } = open((body) => {
      if (body.keepConversations) return held();
      plain += 1;
      if (plain === 1) throw new TypeError("Failed to fetch");
      return saved(body);
    });
    const answer = async (name) => {
      const dialog = await readQuestion();
      await userEvent.click(within(dialog).getByRole("button", { name }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    };
    await lower(1);
    await answer("Lower the maximum");
    await screen.findByTestId("scaling-save-error");
    await lower(2);
    await answer("Cancel");
    await lower(1);
    await question();
    expect(
      sent.map(({ body }) => [body.max, Boolean(body.keepConversations)]),
    ).toEqual([
      [1, true],
      [1, false],
      [2, true],
      [1, true],
    ]);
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

  it("sends the same change again when its answer got lost after a yes", async () => {
    let plain = 0;
    const { sent } = open((body) => {
      if (body.keepConversations) return held();
      plain += 1;
      if (plain === 1) throw new TypeError("Failed to fetch");
      return saved(body);
    });
    await lower();
    await userEvent.click(
      within(await readQuestion()).getByRole("button", {
        name: "Lower the maximum",
      }),
    );
    await screen.findByTestId("scaling-save-error");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await save();
    await screen.findByText("Scaling settings saved.");
    expect(sent.map((s) => Boolean(s.body.keepConversations))).toEqual([
      true,
      false,
      false,
    ]);
    expect(sent[2].key).toBe(sent[1].key);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("sends the same change again when a sign-in check came between the lost answer and the next press", async () => {
    let plain = 0;
    const exchange = { fails: null };
    const { sent } = open(
      (body) => {
        if (body.keepConversations) return held();
        plain += 1;
        if (plain === 1) throw new TypeError("Failed to fetch");
        return saved(body);
      },
      undefined,
      undefined,
      undefined,
      exchange,
    );
    await lower();
    await userEvent.click(
      within(await readQuestion()).getByRole("button", {
        name: "Lower the maximum",
      }),
    );
    await screen.findByTestId("scaling-save-error");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    exchange.fails = new OmegaError({
      state: OMEGA_STATE.REAUTH,
      status: 401,
      code: "omega_reauthentication_required",
    });
    await save();
    await waitFor(() =>
      expect(screen.getByTestId("scaling-save-error")).toHaveTextContent(
        "Future AGI needs a recent check that it's you",
      ),
    );
    expect(sent).toHaveLength(2);

    exchange.fails = null;
    await save();
    await screen.findByText("Scaling settings saved.");
    expect(sent.map((s) => Boolean(s.body.keepConversations))).toEqual([
      true,
      false,
      false,
    ]);
    expect(sent[2].key).toBe(sent[1].key);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    [
      "was refused",
      () => refusal(403, "forbidden", "Only an admin may do this."),
      1,
    ],
    [
      "was for another number",
      () => refusal(502, "bad_gateway", "Bad gateway"),
      2,
    ],
  ])("asks again when the change after a yes %s", async (_, fail, next) => {
    const { sent } = open((body) => (body.keepConversations ? held() : fail()));
    await lower();
    await userEvent.click(
      within(await readQuestion()).getByRole("button", {
        name: "Lower the maximum",
      }),
    );
    await screen.findByTestId("scaling-save-error");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await lower(next);
    await question();
    expect(sent.at(-1).body).toEqual({
      min: 0,
      max: next,
      expectedGeneration: 7,
      keepConversations: true,
    });
  });

  it("asks over another section of the settings when the server took its time", async () => {
    let answer;
    open(() => new Promise((resolve) => (answer = () => resolve(held()))));
    await lower();
    await userEvent.click(screen.getByTestId("settings-subtab-domains"));
    expect(screen.queryByTestId("scaling-max-replicas")).toBeNull();
    await act(async () => answer());
    expect(await question()).toHaveTextContent(
      "Lower the maximum of greeter to 1 replica?",
    );
  });

  it("says that nothing was lowered when the settings are closed by then", async () => {
    let answer;
    const { leave } = open(
      () => new Promise((resolve) => (answer = () => resolve(held()))),
    );
    await lower();
    act(leave);
    await act(async () => answer());
    expect(
      await screen.findByText(
        "The maximum of greeter is not lowered yet: there is a question to answer first. Save it again in the settings.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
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

/** The question's text for a maximum of 1 instead of 3. */
const words = (detail, replicaCap) =>
  lowerMaximumQuestion({ name: "greeter", from: 3, to: 1, detail, replicaCap })
    .description;
const AGAIN =
  "What is stored there cannot be opened while the maximum is 1. Nothing is deleted: it can be opened again with a maximum of 3, as long as that many are allowed.";

describe("the words of the question", () => {
  it("leave out what is not there", () => {
    expect(words({ ...HOLDS, conversations: 1, runs: 0 })).toBe(
      `At least 1 conversation was started on replicas that will be switched off. ${AGAIN}`,
    );
    expect(words({ ...HOLDS, conversations: 1, runs: 1 })).toBe(
      `At least 1 conversation and 1 run were started on replicas that will be switched off. ${AGAIN}`,
    );
  });

  it.each([
    [
      { conversations: 2, runs: null },
      "At least 2 conversations were started on replicas that will be switched off, and there may be runs too.",
    ],
    [
      { conversations: null, runs: 1 },
      "At least 1 run was started on replicas that will be switched off, and there may be conversations too.",
    ],
    [
      { conversations: 0, runs: null },
      "Runs may be stored on replicas that will be switched off.",
    ],
    [
      { conversations: null, runs: null },
      "Conversations and runs may be stored on replicas that will be switched off.",
    ],
  ])("say what is not known, and what is: %o", (numbers, sentence) => {
    expect(words({ ...HOLDS, ...numbers })).toBe(`${sentence} ${AGAIN}`);
  });

  it("show no number and promise nothing when the server gave none", () => {
    for (const detail of [undefined, null, {}, { conversations: "many" }])
      expect(words(detail, { cap: 10, from: "plan" })).toBe(
        "Conversations and runs may be stored on replicas that will be switched off. What is stored there cannot be opened while the maximum is 1. Nothing is deleted.",
      );
  });

  it("count the replicas in the title", () => {
    const title = (to) =>
      lowerMaximumQuestion({ name: "greeter", from: 3, to, detail: HOLDS })
        .title;
    expect(title(1)).toBe("Lower the maximum of greeter to 1 replica?");
    expect(title(2)).toBe("Lower the maximum of greeter to 2 replicas?");
  });
});

describe("the way back", () => {
  const until = (above) =>
    `so the maximum cannot be set back to 3 afterwards: what is stored on replicas above ${above} cannot be opened again until that changes.`;

  it("is open when the server says so, whatever the page read about the plan before", () => {
    for (const replicaCap of [
      undefined,
      { cap: null, from: null },
      { cap: 2, from: "plan" },
      { cap: 3, from: "plan" },
      { cap: "unlimited", from: "plan" },
    ])
      expect(words(HOLDS, replicaCap)).toMatch(AGAIN);
  });

  it("is closed when the server says so, and names whose limit it is when that is known", () => {
    const two = { ...HOLDS, highestMaximum: 2 };
    expect(words(two, { cap: 2, from: "plan" })).toMatch(
      `Nothing is deleted. Your plan allows at most 2 replicas now, ${until(2)}`,
    );
    expect(words(two, { cap: 2, from: "server" })).toMatch(
      `Nothing is deleted. This server allows at most 2 replicas now, ${until(2)}`,
    );
    expect(words(two, { cap: 2, from: "deployment" })).toMatch(
      `Nothing is deleted. This deployment may have at most 2 replicas now, ${until(2)}`,
    );
    for (const other of [undefined, { cap: 10, from: "plan" }])
      expect(words(two, other)).toMatch(
        `Nothing is deleted. Now at most 2 replicas are allowed, ${until(2)}`,
      );
    expect(words({ ...HOLDS, highestMaximum: 1 })).toMatch(
      `Nothing is deleted. Now at most 1 replica is allowed, ${until(1)}`,
    );
  });

  it("is closed by the plan that the page knows when the server says nothing about it", () => {
    const { highestMaximum: _, ...numbers } = HOLDS;
    expect(words(numbers, { cap: 2, from: "plan" })).toMatch(
      `Nothing is deleted. Your plan allows at most 2 replicas now, ${until(2)}`,
    );
    expect(words(numbers, { cap: 10, from: "plan" })).toMatch(
      /cannot be opened while the maximum is 1\. Nothing is deleted\.$/,
    );
  });

  it("is spoken of also when nothing is stored", () => {
    expect(
      words(
        { conversations: 0, runs: 0, calls: 1, highestMaximum: 2 },
        { cap: 2, from: "plan" },
      ),
    ).toBe(
      "Replicas above 1 will be switched off. Your plan allows at most 2 replicas now, so the maximum cannot be set back to 3 afterwards. 1 call or run is in progress there now and can be cut off.",
    );
  });
});

describe("what is in progress on those replicas", () => {
  it("can be cut off, which comes after what can be opened again", () => {
    expect(words({ ...HOLDS, calls: 2 })).toBe(
      `At least 28 conversations and 22 runs were started on replicas that will be switched off. ${AGAIN} 2 calls or runs are in progress there now and can be cut off.`,
    );
    expect(words(HOLDS)).not.toMatch(/in progress/);
  });

  it("is all there is to say when nothing is stored", () => {
    const only = { conversations: 0, runs: 0, highestMaximum: 3 };
    expect(words({ ...only, calls: 1 })).toBe(
      "Replicas above 1 will be switched off. 1 call or run is in progress there now and can be cut off.",
    );
    expect(words({ ...only, calls: null })).toBe(
      "Replicas above 1 will be switched off. Calls and runs that are in progress there now can be cut off.",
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
