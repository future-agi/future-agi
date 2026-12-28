# Demo recordings

Two recorders share this folder. `run.sh <flow>` records any product flow of `flows/`; `run.sh record`
records the Skills + Agent contexts walkthrough. Neither is a test, and neither is collected by
`playwright.config.ts`. Videos are never committed.

## Product flows

One file in `flows/` per flow: named steps, a caption and the expected result for each. A step fails, and the
take with it, when its expected result is not on screen.

```bash
# from e2e/
demo/run.sh flows              # every flow dry: prints the steps, checks each selector and route in the source
demo/run.sh gateway            # one flow dry; no browser, stack or account
demo/run.sh gateway take-01    # record it on the desktop (1440x900) and, where the flow has one, the phone (390x844)
```

The dry run compares every control a flow uses with `frontend/src`. Pages framed inside the app are built from
their own source; give its folder as `DEMO_CONSOLE_SRC` to check those as well, otherwise they are listed as not
checkable. Pages of other companies (payment, sign-in) can only be proven by a take. "Found" means that the words
are written in that file, not that the page shows them: rehearse a flow with `DEMO_FAST=1` before its take.

The gateway flow needs a cloud deployment: AI Gateway credits and the Billing page exist only there. A new account gets
its password through a link in an e-mail, so give a command that waits for that e-mail as `DEMO_SIGNUP_LINK_COMMAND`.
The dry run says what else the stack needs.

The phone take of a flow follows its desktop take on the same stack. What works only once, such as an address to sign
up with or a person who has not connected an app yet, is read for the phone as `<NAME>_PHONE`; the dry run lists it.

A take needs Chromium, ffmpeg, ffprobe and tesseract, and gets its addresses and accounts from the environment
only. The dry run lists what a flow needs.

| Name | Meaning |
| --- | --- |
| `DEMO_APP_URL` | The app to record. Required. |
| `DEMO_EMAIL`, `DEMO_PASSWORD` | The synthetic account that signs in before the first frame. |
| `DEMO_HEAD_SHA` | The commit the recorded stack was built from, or `checkout` if that is this checkout. Required; only the self-host flow reads it from the clone that it installs. That install pulls the published images its commit names. |
| `DEMO_BROWSER_STATE` | A Playwright storage state with the synthetic person signed in at the app to connect. The recorder presses the approve button there, it does not sign in. |
| `DEMO_OTHER_SHAS` | `name=sha,...` for parts of the stack built from their own commit. |
| `DEMO_MODE` | `real` (default) calls real models. `fixture` opens with a "Simulated" card and says so in every caption. |
| `DEMO_KNOWN_ISSUES` | `{"<step name>":"<what is wrong>"}`. Captioned in the step and listed in the manifest, never hidden. |
| `DEMO_EMAIL_DOMAIN`, `DEMO_ALLOWED_EMAIL_DOMAINS`, `DEMO_ALLOWED_EMAILS` | Addresses that may be on screen besides `*.example`. |
| `DEMO_FORBIDDEN_TERMS` | More words that may not be on screen, such as names of machines. Never commit them. |
| `DEMO_ALLOWED_TERMS` | Whole matches that may be, such as the home folder inside a sandbox. |
| `DEMO_INTERNAL_ONLY` | A reason, when a take may only be shown inside the company. |
| `DEMO_VIEWPORTS`, `DEMO_STEPS`, `DEMO_FAST=1` | A rehearsal: one viewport, some steps (`3,4`), short pauses. A take of some steps is never clean. |
| `DEMO_TERMINAL_DIR` | Folder for the commands of a flow; put the scripts it runs there (`app.py`, `experiment.py`, ...). |
| `DEMO_LOCAL_CA=1` | The app is served with a certificate of a local CA (`public-origin.mjs`). |
| `DEMO_FRAME_AUDIT=off` | Leaves out reading the finished frames, for a rehearsal without tesseract. The manifest says so, and the take is never clean. |
| `DEMO_OUT_ROOT` | Where takes go; `~/demo-out` by default. |

A take ends in `<take>/<flow>-<viewport>/`:

- `<flow>.mp4`, `<flow>.webm`, `chapters.md`, `frames/`, `contact/`: the edited video and the sheets for looking
  it through. Captions are in a band below the app frame, so they never cover the product.
- `audit.json`: what `recorder/audit.ts` found in the text on screen (read from the page twice a second), the text
  read off the finished frames, and the captions and terminal lines. It looks for keys and tokens, private and
  loopback addresses, staging hosts and access proxies, home folders, names of the recording machine and e-mail
  addresses outside the synthetic domain. A hit means a new take. Nothing is blurred.
- `manifest.json`: the head sha, the steps with their results, the known issues, the audit result and the sha256
  of every file. Only a take with `"clean": true` may be shown.
- `raw.webm`: the uncut recording. It holds the sign-in and the off-camera stretches, so it never leaves the
  recording machine.

To add a flow, copy a file of `flows/`, point its targets at the files the words come from, and run it dry.

## Skills + Agent contexts walkthrough

Records the product walkthrough video against a running Standalone E2E stack.
```bash
# on the stack host, from the repo root: Standalone stack with a public HTTPS origin
VITE_HOST_API=https://api.acme-support.example E2E_STACK=standalone bin/e2e up
docker compose --env-file e2e/stack/standalone-e2e.env -f docker-compose.yml \
  -f e2e/stack/docker-compose.standalone-e2e.yml -f e2e/demo/docker-compose.demo.yml \
  -p futureagi-e2e-standalone up -d --wait --no-deps app      # runtime display name for the story
echo "127.0.0.1 app.acme-support.example api.acme-support.example" | sudo tee -a /etc/hosts
sudo node e2e/demo/public-origin.mjs leaf.pem leaf.key        # TLS cert for both names, signed by a local CA

# from e2e/
demo/run.sh all <take> <email-domain> [fast=0|1] [chapters]   # fresh synthetic org + recording
demo/verify-install.sh <take>                                  # optional: ZIP install of the skill, compare locks
python3 demo/postprocess.py raw.webm events.json out/          # edit, chapters, frames (ffmpeg)
DEMO_HEAD_SHA=checkout node demo/recorder/manifest.ts ~/demo-out/<take>   # head sha and sha256 of every file of the take
```

- `setup.mjs` creates the synthetic "Acme Support" workspace through public APIs only: signup (the
  E2E clean-signup route), an invited admin author, five published skills, two contexts
  (`support-agent` follows production except a deliberate `escalation-tone` pin; `returns-desk`
  pins `refund-policy` v1), reviewed application cases, spend allowance and the fixture provider key.
- `walkthrough.demo.ts` drives the real UI for all eight chapters with a cursor highlight
  (`overlay.ts`). Captions are events, not page overlays: `postprocess.py` renders them in a band below
  the 1440x810 app frame, one line each, held at least 4 s. Model behaviour comes from the deterministic
  skills-fakes fixture (the title card says model responses are simulated); the only difference between
  arms is the bytes each context delivers. Chapter 8 runs the copied API command during the take and
  shows its real output in a terminal frame.
- `public-origin.mjs` (recording only) serves the stack as `https://app.acme-support.example` and
  `https://api.acme-support.example`, so the install commands and API host on camera are not loopback
  addresses. The browser context accepts the local CA; `verify-install.sh` passes it to curl.
- `events.json` marks chapters, captions, page loads, long runs, hidden steps and every stretch in which
  the page showed a loading placeholder (skeleton, busy or "Loading" region, reported by the page); `audit` events list
  whatever `recorder/audit.ts` would stop at when a caption appears; `note` events
  record the values read from the UI (ship/hold, repair outcome, digests). `postprocess.py` removes
  placeholders, page loads, hidden steps and most of each run wait, then writes the mp4, webm,
  chapters.md, frames and per-second contact sheets for the frame audit.
