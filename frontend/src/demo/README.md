# Demo mode

Today's app on invented sample data. No backend and no sign-in. It does nothing
unless `VITE_DEMO_MODE` is `true`.

## Run it

Needs Node 22.18 or later. Paste from the root of the repository:

```bash
git fetch origin feat/prototype-dev-plus-gaps && git switch feat/prototype-dev-plus-gaps && cd frontend && yarn install --frozen-lockfile && VITE_DEMO_MODE=true VITE_HOST_API=http://localhost:8000 VITE_ENVIRONMENT=demo VITE_OMEGA_CONSOLE=0 npx vite --port 3031 --open /dashboard/simulate/environments
```

It opens <http://localhost:3031/dashboard/simulate/environments>. Nothing needs
to listen on port 8000. For a static build, use the same variables with
`npx vite build`; if it runs out of memory, add
`NODE_OPTIONS=--max-old-space-size=8192`.

## What is left to build

`{store}` is `8bce0f8b-3951-40b1-af31-5d794a8df1bb` (Store support) and `{runs}` is
`/dashboard/simulate/environments/{store}/runs/919a209f-609f-4441-ab43-cb294806f3af`.

| Feature                            | Where to click                                                                                               | URL                                                                                                                               | Already in dev                                                     | Added here                                                                                                                    | What the backend still needs                                                                                                                          |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Compare versions                   | Environments → Store support → Runs → tick Run 10 and Run 8 → Compare                                        | `/dashboard/simulate/environments/{store}/compare?runs=fa7e92f8-2c3f-4236-af58-4dde5098e508,29ccd113-b05e-4cad-a16e-12559b48c0e3` | Comparing runs, version numbers on each run                        | A notice when the environment or scenarios changed between runs; View changes opens a drawer                                  | Nothing: it reads fields runs already have                                                                                                            |
| Bridge run and new baseline        | Open any finished run → ⋯ → Mark as bridge run or new baseline                                               | `{runs}/fa7e92f8-2c3f-4236-af58-4dde5098e508`                                                                                     | –                                                                  | The marks in the ⋯ menu, and a tag on the run, in the runs table and in compare                                               | `comparison_mark` on runs, and `PUT /simulate/v3/test-executions/{id}/comparison-mark/` with `{kind}`                                                 |
| Refresh sources                    | Store support → World → Sources → Review changes                                                             | `/dashboard/simulate/environments/{store}?tab=world`                                                                              | The sources table                                                  | "Changed" on a source, and a drawer to tick which changes and out-of-date scenarios to apply                                  | `changed_upstream` on sources, `GET …/sources/{source_id}/changes/`, and `POST …/changes/accept/`, which saves a new environment and scenario version |
| Interrupt and retry                | The clock icon beside Search commands → Hotel booking desk → Answer                                          | any page                                                                                                                          | Stop, retry, resume, interrupted runs, the builder's question card | The Activity icon and its list, an alert when a build stops for an answer, and clearer text while a build waits for an answer | `GET /simulate/api/active-work/` and the `simulate.activeWork` capability                                                                             |
| Environment from a container image | Environments → Build environment → Inspect an image                                                          | `/dashboard/simulate/environments`                                                                                                | Inspect, review, build and private release                         | The "Checks" card: what the build tested before publishing                                                                    | `checks` is already sent. Also save the details when a check fails and the build stops                                                                |
| RL endpoints                       | RL training → any run                                                                                        | `/dashboard/simulate/rl-training`                                                                                                 | Everything                                                         | Sample data only                                                                                                              | SDK publishing, a scale test and docs. No missing screen found                                                                                        |
| Run with ALK                       | Environments → Build environment, or Agents → New agent → GitHub → Connect → Run it on your machine with ALK | `/dashboard/simulate/environments?build=github`                                                                                   | The section, when building an environment                          | The same section under New agent, for GitHub and Upload                                                                       | Nothing found                                                                                                                                         |
| Create key and the Keys page       | Open the URL → Create API key                                                                                | `/dashboard/keys`                                                                                                                 | The Keys page, creating a key                                      | Asking where the code runs first, the new table, and filters by creator, status and workspace                                 | `filter_options` (creators, statuses, workspaces) and those three filters on the key list, and each key's workspace                                   |
| Evidence access per role           | –                                                                                                            | –                                                                                                                                 | –                                                                  | –                                                                                                                             | Backend and docs work. No screen designed                                                                                                             |
| SDK guide                          | –                                                                                                            | –                                                                                                                                 | –                                                                  | –                                                                                                                             | Docs work. No screen designed                                                                                                                         |

The new requests are listed in `src/api/contracts/api-contract-exceptions.js`.
Each added control stays hidden until the backend sends its field or capability.

## Good to know

- Reload the page to reset everything. Changes live in memory only.
- A new build takes under a minute, and new runs and epochs move on their own.
- An image name containing `private` is refused until you enter a token.
- Naming a key `Trace dashboard` shows the error for a name already in use.
- A screen with no sample data shows its normal empty state.
- Requests with no answer are listed in `window.__demoMisses`.

## How it works

`entry.js` loads `demoMode.js` before the app when the flag is on. It answers
every API call from `routes.js`, then `empties.json`, then an empty answer in the
shape of the API contract (`contractAnswers.js`). The invented records are in
`data/world`; the answers built from them are in `data/simulate`.
