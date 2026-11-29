# Security Policy

## Reporting a Vulnerability

The Future AGI team takes security seriously. If you discover a security vulnerability in Future AGI, please report it privately — **do not open a public GitHub issue.**

**Email:** **security@futureagi.com**

Please include as much of the following as you can:

- Type of issue (e.g. authentication bypass, SQL injection, SSRF, RCE)
- Full paths of source file(s) related to the manifestation of the issue
- Location of the affected source code (tag / branch / commit / direct URL)
- Any special configuration required to reproduce the issue
- Step-by-step instructions to reproduce the issue
- Proof-of-concept or exploit code (if possible)
- Impact of the issue — how an attacker might exploit it

## Response timeline

- **Acknowledgement:** within 24 hours of report (Mon–Fri, Pacific & IST)
- **Initial assessment:** within 3 business days
- **Fix target:** depends on severity (see below)
- **Public disclosure:** coordinated with the reporter, typically 7–90 days after a patch is available

### Severity and fix targets

| Severity | Examples | Target |
|---|---|---|
| 🔴 Critical | RCE, auth bypass, mass data exposure | Patch within 72 hours |
| 🟠 High | Privilege escalation, tenant isolation breach, credential leak | Patch within 7 days |
| 🟡 Medium | XSS, CSRF, information disclosure (scoped) | Patch within 30 days |
| 🟢 Low | Rate-limit bypass, minor info leak, hardening gaps | Next scheduled release |

### Release image reports

Each release tag run (`.github/workflows/release-images.yml`) scans the images
it builds in this repository, on each architecture, before the image's tags
move:

- `futureagi/future-agi` (the default tags and `-slim`)
- `futureagi/standalone`
- `futureagi/frontend`
- `futureagi/agentcc-gateway`
- `futureagi/serving` (CPU, and the amd64-only `-gpu` variant)
- `futureagi/fi-collector`
- `futureagi/code-executor`
- `futureagi/future-agi-simulation-runner` (amd64 only)
- `futureagi/code-executor-base`, in a release that publishes a new pinned
  tag of it. A tag that is already published is not rebuilt or scanned
  again; its packages are still reported as part of `futureagi/code-executor`,
  which is built on it.

Not covered by this workflow:

- The error-feed worker image (`futureagi/omega-error-feed-worker`). It is
  built and published in the separate `omega-error-feed-worker` repository;
  the release run starts that build and checks the published digest, but does
  not scan the image.
- The other base images (`future-agi-base`, `serving-base`, `frontend-base`,
  `agentcc-gateway-base`, `fi-collector-base`). They are published by hand
  through `base-image-publish.yml`, which scans only when a release asks it to.

The release run's job summary lists the fixable Critical and High package
findings per image, and a workflow artifact keeps each image's JSON and
Markdown report for 90 days.

The report does not block a release yet. The build workflow
(`.github/workflows/build-image-multiarch.yml`) has a default-off
`release-image-scan-enforce` switch; it is turned on in a later release, after
the statement baseline is reviewed. From then on a fixable Critical finding that
no statement covers stops that image from publishing.

Release statements (OpenVEX) record findings that do not affect an image.
`deploy/release-statements.lock` pins one signed statements document: its OCI
reference by `sha256` digest, and the keyless signer identity and OIDC issuer
it must verify against. The lock is empty until the first document is
published, and a new document only takes effect through a pull request that
updates the pin. With no pin, or when the pinned document cannot be fetched or
verified, a report-mode scan warns and reports every finding; an enforce-mode
scan fails. A statement covers a finding only while its status is
`not_affected` or `fixed` and its `review_by` date, at most 90 days ahead, has
not passed.

**Image patching targets:**

- **Base images:** a moved base digest flagged by the weekly digest check is
  updated within **7 days**. Every release rebuilds on current base digests and
  the current lock file.
- **Fixable Critical:** fixed in a patch release within **7 days**, or covered
  by a reviewed statement.
- **Fixable High:** fixed within **30 days**, or covered by a reviewed
  statement.
- **When the clock starts:** for findings in the first release that publishes
  this report, at that release's tag; for later findings, when a release report
  or the digest check first shows them on a shipped image.
- **Statements expire:** each has a `review_by` date no more than **90 days**
  after it is issued, covers nothing after that date, and is reviewed again.

## Scope

**In scope:**

- The main repo: `future-agi/future-agi`
- Published SDKs: `ai-evaluation` (PyPI), `@traceai/*` (npm), and their Go/Java counterparts
- Managed Cloud: `app.futureagi.com`, `api.futureagi.com`, `cloud.futureagi.com`
- The agentcc gateway: `agentcc-gateway/`

**Out of scope:**

- Third-party integrations (report to the upstream vendor)
- Denial-of-service via traffic volume
- Social-engineering attacks on Future AGI employees
- Physical attacks on Future AGI infrastructure
- Spam / brute-force on public marketing pages

## Safe harbor

We will not pursue legal action against security researchers who:

- Make a good-faith effort to avoid privacy violations, destruction of data, and interruption of service
- Only interact with accounts they own or with explicit permission of the account holder
- Do not exploit a vulnerability beyond what is necessary to confirm its existence
- Report the vulnerability promptly
- Do not publicly disclose the vulnerability before a patch is released

## Acknowledgement

We maintain a [Security Researcher Hall of Fame](https://futureagi.com/security/hall-of-fame) and are happy to credit reporters who wish to be named. For qualifying reports, we run a bug bounty via HackerOne — contact security@futureagi.com for details.

## PGP

If you prefer encrypted communication, our PGP key is available at:
<https://futureagi.com/.well-known/pgp-key.txt>

---

Thanks for helping keep Future AGI and our users safe. ❤️
