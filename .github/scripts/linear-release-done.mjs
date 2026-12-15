#!/usr/bin/env node
// Reconcile Linear tickets against a platform release.
//
// When a stable release tag (vX.Y.Z) lands on main, find every Tech (TH-) ticket
// shipped in the release and act on it by its current state:
//   • "Ready to Merge"        → move to Done + comment the release link (auto-close)
//   • any other in-flight state (In Review / In Progress / Todo / …)
//                             → do NOT auto-close; comment on the ticket, and list
//                               it in a single #tech message asking owners to close
//   • terminal / not-in-flight (Done, Canceled, Backlog, Icebox, Triage, On hold)
//                             → skip
// The goal is that shipped tickets end up closed: what can be closed safely is
// closed automatically; the rest are surfaced in #tech so their owners close them.
//
// Ticket discovery: diff the previous stable tag against this one (paged: a big
// release has thousands of commits), harvest PR
// numbers from the commit messages (squash `(#123)` and `Merge pull request #123`),
// and union TH- ids from the release body, commit messages, and each PR's title +
// body — so a ticket referenced only in a PR description is still caught, and one
// PR can close several tickets. Branch names are NOT used (repo convention
// `type/short-description` carries no ticket id).
//
// Scope: Tech team only. Customer (CSR-) tickets are intentionally left alone.
//
// Env:
//   LINEAR_API_KEY     Linear service-account key (member of the Tech team)
//   GITHUB_TOKEN       default Actions token (read releases/PRs/commits)
//   GITHUB_REPOSITORY  owner/repo (e.g. future-agi/future-agi)
//   VERSION            release tag, e.g. v1.23.0
//   RELEASE_URL        link to the release (used in comments/messages)
//   SLACK_BOT_TOKEN    bot token (chat:write) — posts the #tech message + summary
//   SLACK_TECH_CHANNEL channel id for the nudge message + summary (e.g. C06...)
//   SLACK_WEBHOOK_URL  optional fallback when SLACK_BOT_TOKEN is unset
//   DRY_RUN            "true" → log intended writes only, change nothing

const {
  LINEAR_API_KEY,
  GITHUB_TOKEN,
  GITHUB_REPOSITORY,
  VERSION,
  RELEASE_URL,
  SLACK_BOT_TOKEN,
  SLACK_TECH_CHANNEL,
  SLACK_WEBHOOK_URL,
  DRY_RUN,
} = process.env

if (!LINEAR_API_KEY)    die('LINEAR_API_KEY is required')
if (!GITHUB_TOKEN)      die('GITHUB_TOKEN is required')
if (!GITHUB_REPOSITORY) die('GITHUB_REPOSITORY is required')
if (!VERSION)           die('VERSION is required')

const [OWNER, REPO] = GITHUB_REPOSITORY.split('/')
const DRY = DRY_RUN === 'true'

// Linear team prefixes to look for. Tech only by design; add keys to widen scope.
const TEAM_PREFIXES = ['TH']
const ID_RE = new RegExp(`\\b(${TEAM_PREFIXES.join('|')})-\\d+\\b`, 'gi')

// State whose tickets are auto-closed to Done (clearly shipped + approved).
const CLOSE_STATES = new Set(['Ready to Merge'])
// Never act on these — terminal, or explicitly not in-flight. Everything that is
// neither a CLOSE_STATE nor skipped is treated as "in flight" → surfaced in #tech.
const SKIP_TYPES = new Set(['completed', 'canceled', 'duplicate', 'triage', 'backlog'])
const SKIP_STATE_NAMES = new Set(['On hold'])

const CONCURRENCY = 8

// ── Linear API ──────────────────────────────────────────────────────────────

// Linear answers a lookup of a ticket that doesn't exist (deleted, mistyped id)
// with an error, not a null issue.
const isNotFound = e => e.extensions?.code === 'INPUT_ERROR' && /^Entity not found/.test(e.message ?? '')

async function linearQuery(query, variables = {}, { notFoundIsNull = false } = {}) {
  const res = await fetch('https://api.linear.app/graphql', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: LINEAR_API_KEY },
    body: JSON.stringify({ query, variables }),
  })
  const json = await res.json()
  if (json.errors) {
    if (notFoundIsNull && json.errors.every(isNotFound)) return null
    throw new Error(`Linear API error: ${JSON.stringify(json.errors)}`)
  }
  return json.data
}

// Look up tickets in batches: one query per team and LINEAR_BATCH numbers, not one
// per ticket (a big release references hundreds). An id Linear doesn't have
// (deleted, mistyped) is simply absent from the answer, so it maps to null and is
// listed in the Slack message instead of stopping the whole sync.
const LINEAR_BATCH = 50
async function resolveIssues(identifiers) {
  const out = new Map(identifiers.map(id => [id, null]))
  const byTeam = new Map()
  for (const id of identifiers) {
    const [key, num] = id.split('-')
    if (!byTeam.has(key)) byTeam.set(key, [])
    byTeam.get(key).push(Number(num))
  }
  for (const [key, numbers] of byTeam) {
    for (let i = 0; i < numbers.length; i += LINEAR_BATCH) {
      const batch = numbers.slice(i, i + LINEAR_BATCH)
      const data = await linearQuery(`
        query($key: String!, $numbers: [Float!]) {
          issues(first: ${LINEAR_BATCH}, includeArchived: true, filter: { team: { key: { eq: $key } }, number: { in: $numbers } }) {
            nodes {
              id
              identifier
              title
              url
              state { id name type }
              assignee { displayName }
              team { key states { nodes { id name type } } }
            }
          }
        }
      `, { key, numbers: batch })
      for (const issue of data?.issues?.nodes ?? []) out.set(issue.identifier.toUpperCase(), toIssue(issue))
    }
  }
  // A ticket moved to another team answers to its old identifier only through
  // issue(id:), so look up the few the batch missed one by one.
  for (const [id, found] of out) {
    if (found) continue
    const data = await linearQuery(`
      query($id: String!) {
        issue(id: $id) {
          id identifier title url
          state { id name type }
          assignee { displayName }
          team { key states { nodes { id name type } } }
        }
      }
    `, { id }, { notFoundIsNull: true })
    if (data?.issue) out.set(id, toIssue(data.issue))
  }
  return out
}

function toIssue(issue) {
  const states = issue.team?.states?.nodes ?? []
  const done =
    states.find(s => s.type === 'completed' && s.name === 'Done') ??
    states.find(s => s.type === 'completed')
  return {
    id:           issue.id,
    identifier:   issue.identifier,
    title:        issue.title ?? '',
    url:          issue.url ?? '',
    stateName:    issue.state?.name ?? '(unknown)',
    stateType:    issue.state?.type ?? '(unknown)',
    assigneeName: issue.assignee?.displayName ?? null,
    doneStateId:  done?.id ?? null,
    doneName:     done?.name ?? null,
  }
}

async function moveIssueToDone(issue) {
  if (DRY) { log(`  [dry] ${issue.identifier}: ${issue.stateName} → ${issue.doneName}`); return true }
  const data = await linearQuery(`
    mutation($id: String!, $stateId: String!) {
      issueUpdate(id: $id, input: { stateId: $stateId }) { success }
    }
  `, { id: issue.id, stateId: issue.doneStateId })
  return data?.issueUpdate?.success === true
}

async function commentOnIssue(issue, body) {
  if (DRY) { log(`  [dry] ${issue.identifier}: comment "${body}"`); return }
  await linearQuery(`
    mutation($issueId: String!, $body: String!) {
      commentCreate(input: { issueId: $issueId, body: $body }) { success }
    }
  `, { issueId: issue.id, body })
}

// ── GitHub API ────────────────────────────────────────────────────────────────

async function gh(path) {
  const res = await fetch(`https://api.github.com${path}`, {
    headers: {
      Authorization: `token ${GITHUB_TOKEN}`,
      Accept: 'application/vnd.github+json',
      'User-Agent': 'linear-release-done',
    },
  })
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`GitHub API ${res.status} on ${path}: ${await res.text()}`)
  return res.json()
}

async function getReleaseBody(version) {
  const rel = await gh(`/repos/${OWNER}/${REPO}/releases/tags/${encodeURIComponent(version)}`)
  return rel?.body ?? ''
}

async function ghGraphql(query, variables = {}) {
  const res = await fetch('https://api.github.com/graphql', {
    method: 'POST',
    headers: {
      Authorization: `bearer ${GITHUB_TOKEN}`,
      'Content-Type': 'application/json',
      'User-Agent': 'linear-release-done',
    },
    body: JSON.stringify({ query, variables }),
  })
  if (!res.ok) throw new Error(`GitHub GraphQL ${res.status}: ${await res.text()}`)
  const json = await res.json()
  // A number that is an issue, not a PR, comes back as a NOT_FOUND error for its
  // alias with the rest of the batch intact; anything else is a real failure.
  const real = (json.errors ?? []).filter(e => e.type !== 'NOT_FOUND')
  if (real.length) throw new Error(`GitHub GraphQL error: ${JSON.stringify(real)}`)
  return json.data
}

// Title + body of each PR, GH_BATCH per GraphQL query instead of one REST call
// per PR (a big release merges hundreds). A number that isn't a PR maps to ''.
const GH_BATCH = 50
async function getPrTexts(allNumbers) {
  const out = new Map(allNumbers.map(n => [n, '']))
  // GraphQL's Int is 32-bit; a stray "#99999999999" in the release body is no PR.
  const numbers = allNumbers.filter(n => Number.isSafeInteger(n) && n > 0 && n <= 2147483647)
  for (let i = 0; i < numbers.length; i += GH_BATCH) {
    const batch = numbers.slice(i, i + GH_BATCH)
    const fields = batch.map(n => `p${n}: pullRequest(number: ${n}) { title body }`).join('\n')
    const data = await ghGraphql(`query($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { ${fields} } }`, { owner: OWNER, repo: REPO })
    for (const n of batch) {
      const pr = data?.repository?.[`p${n}`]
      if (pr) out.set(n, `${pr.title ?? ''}\n${pr.body ?? ''}`)
    }
  }
  return out
}

async function previousStableTag(version) {
  // Every tag, not just the first page: past 100 tags this version or the one
  // before it can sit on a later page, and the sync would then scan nothing.
  const names = []
  for (let page = 1; page <= 20; page++) {
    const batch = await gh(`/repos/${OWNER}/${REPO}/tags?per_page=100&page=${page}`) ?? []
    names.push(...batch.map(t => t.name))
    if (batch.length < 100) break
  }
  const stable = names.filter(n => /^v\d+\.\d+\.\d+$/.test(n)).sort(cmpSemverDesc)
  const idx = stable.indexOf(version)
  return idx >= 0 && idx + 1 < stable.length ? stable[idx + 1] : null
}

// Diff the previous stable tag against this one and harvest PR numbers and ticket
// ids from every commit message. release-please writes commit-SHA links (not PR
// refs) into the release body, so this compare — not the body — is the reliable
// source of PRs.
async function compareData(version) {
  const prev = await previousStableTag(version)
  if (!prev) return { prev: null, prNumbers: [], seen: [] }
  const commits = await compareCommits(prev, version)
  const prNumbers = new Set()
  const seen = []   // [id, where it was mentioned]
  for (const c of commits) {
    const msg = c.commit?.message ?? ''
    // Only the two real merge formats — squash `(#123)` and merge-commit
    // `Merge pull request #123` — so stray `#123` mentions in prose don't drag
    // unrelated PRs (and their tickets) into the release.
    const MERGE_RE = /(?:\(#|Merge pull request #)(\d+)/g
    const prs = [...msg.matchAll(MERGE_RE)].map(m => Number(m[1]))
    for (const n of prs) prNumbers.add(n)
    // The commit's own PR is the last ref on its first line (a revert's title
    // carries the reverted PR's ref first).
    const own = [...msg.split('\n')[0].matchAll(MERGE_RE)].map(m => Number(m[1])).at(-1) ?? prs[0]
    const where = own ? prLink(own) : `commit ${(c.sha ?? '').slice(0, 7)}`
    for (const id of extractIds(msg)) seen.push([id, where])
  }
  return { prev, prNumbers: [...prNumbers], seen }
}

// Every commit between two tags. Without paging the compare API stops at 250
// commits, and a dev→main promotion can carry thousands, so most of a big
// release's PRs (and their tickets) were never seen.
async function compareCommits(prev, version) {
  const base = `/repos/${OWNER}/${REPO}/compare/${encodeURIComponent(prev)}...${encodeURIComponent(version)}`
  const commits = []
  for (let page = 1; ; page++) {
    const cmp = await gh(`${base}?per_page=100&page=${page}`)
    if (!cmp) { log(`⚠  compare ${prev}...${version} not found: using the release body only`); break }
    commits.push(...(cmp.commits ?? []))
    if (!cmp.commits?.length || commits.length >= (cmp.total_commits ?? 0)) break
  }
  return commits
}

// ── Helpers ─────────────────────────────────────────────────────────────────

function cmpSemverDesc(a, b) {
  const pa = a.slice(1).split('.').map(Number)
  const pb = b.slice(1).split('.').map(Number)
  for (let i = 0; i < 3; i++) if (pa[i] !== pb[i]) return pb[i] - pa[i]
  return 0
}

const prLink = n => `<https://github.com/${OWNER}/${REPO}/pull/${n}|#${n}>`

function extractIds(text) {
  const out = new Set()
  for (const m of (text ?? '').matchAll(ID_RE)) out.add(m[0].toUpperCase())
  return out
}

async function mapWithConcurrency(items, limit, fn) {
  const results = []
  for (let i = 0; i < items.length; i += limit) {
    results.push(...await Promise.all(items.slice(i, i + limit).map(fn)))
  }
  return results
}

function log(...a) { console.log(...a) }
function die(msg) { console.error(`[linear-release-done] ERROR: ${msg}`); process.exit(1) }

// ── Slack ─────────────────────────────────────────────────────────────────────

async function slackPost(text) {
  if (DRY) { log('[dry] would post to Slack:\n' + text); return }
  if (SLACK_BOT_TOKEN && SLACK_TECH_CHANNEL) {
    const res = await fetch('https://slack.com/api/chat.postMessage', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json; charset=utf-8', Authorization: `Bearer ${SLACK_BOT_TOKEN}` },
      body: JSON.stringify({ channel: SLACK_TECH_CHANNEL, text, unfurl_links: false }),
    })
    const json = await res.json()
    if (!json.ok) log(`⚠  Slack chat.postMessage failed: ${json.error}`)
    return
  }
  if (SLACK_WEBHOOK_URL) {
    const res = await fetch(SLACK_WEBHOOK_URL, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }) })
    if (!res.ok) log(`⚠  Slack webhook failed: ${res.status} ${await res.text()}`)
    return
  }
  log('No Slack target configured — skipping message')
}

// A single #tech message: what was auto-closed, and — the important part — what
// shipped but still needs its owner to close it.
async function postSlack({ moved, nudged, skipped, notFound }) {
  const relLink = RELEASE_URL ? `<${RELEASE_URL}|${VERSION}>` : VERSION
  const lines = [`${DRY ? '🧪 *[DRY RUN]* ' : '🚀 '}*Release ${relLink}* — Linear sync`]
  lines.push(moved.length ? `✅ *Auto-closed (${moved.length}):* ${moved.map(m => m.identifier).join(', ')}` : '✅ *Auto-closed:* none')
  if (nudged.length) {
    lines.push(`📣 *Please close if complete (${nudged.length}):*`)
    for (const n of nudged) {
      lines.push(`   • <${n.url}|${n.identifier}> — ${n.stateName}${n.assigneeName ? ` — ${n.assigneeName}` : ' — unassigned'}`)
    }
  }
  // An id no Linear ticket has (deleted, moved, mistyped): shown with where it was
  // mentioned, so someone can fix the reference.
  if (notFound.length) {
    lines.push(`⚠️ *Ticket id not found in Linear (${notFound.length}) — please fix the reference:*`)
    for (const n of [...notFound].sort((a, b) => a.identifier.localeCompare(b.identifier))) {
      lines.push(`   • *${n.identifier}* — mentioned in ${n.where.join(', ')}`)
    }
  }
  if (skipped.length)  lines.push(`⏭️ *Skipped (${skipped.length}):* already Done/terminal`)
  await slackPost(lines.join('\n'))
}

// ── Main ──────────────────────────────────────────────────────────────────────

async function main() {
  log(`[linear-release-done] ${VERSION}${DRY ? ' (dry run)' : ''} on ${GITHUB_REPOSITORY}`)

  // PR numbers from the tag compare (reliable) plus any written into the release
  // body. Ids unioned from release body, commit messages, and each PR's title +
  // body so a ticket referenced in ANY of them is caught.
  const body = await getReleaseBody(VERSION)
  const { prev, prNumbers: cmpPrNumbers, seen } = await compareData(VERSION)

  const prNumbers = new Set(cmpPrNumbers)
  for (const m of body.matchAll(/#(\d+)/g)) prNumbers.add(Number(m[1]))
  log(`[linear-release-done] ${prNumbers.size} PR(s) since ${prev ?? '(no previous tag)'}`)

  // id → where it was mentioned (a PR link, a commit, or the release notes).
  const ids = new Map()
  const note = (id, where) => { if (!ids.has(id)) ids.set(id, new Set()); ids.get(id).add(where) }
  for (const id of extractIds(body)) note(id, 'the release notes')
  for (const [id, where] of seen) note(id, where)
  const prList = [...prNumbers]
  const prTexts = await getPrTexts(prList)
  for (const [n, t] of prTexts) for (const id of extractIds(t)) note(id, prLink(n))

  const identifiers = [...ids.keys()].sort()
  log(`[linear-release-done] ${identifiers.length} ticket reference(s): ${identifiers.join(', ') || '(none)'}`)

  const moved = [], nudged = [], skipped = [], notFound = []

  const issues = await resolveIssues(identifiers)
  await mapWithConcurrency(identifiers, CONCURRENCY, async (identifier) => {
    const issue = issues.get(identifier)
    if (!issue) {
      const where = [...ids.get(identifier)]
      log(`  ❓ ${identifier}: not found in Linear (mentioned in ${where.join(', ')})`)
      notFound.push({ identifier, where }); return
    }

    // Skip terminal / not-in-flight states.
    if (SKIP_TYPES.has(issue.stateType) || SKIP_STATE_NAMES.has(issue.stateName)) {
      log(`  ⏭️  ${issue.identifier}: in "${issue.stateName}" — skipped`)
      skipped.push({ identifier: issue.identifier, reason: issue.stateName }); return
    }

    // Auto-close the states that mean "shipped + approved".
    if (CLOSE_STATES.has(issue.stateName)) {
      if (!issue.doneStateId) {
        log(`  ⚠  ${issue.identifier}: team has no Done state — skipped`)
        skipped.push({ identifier: issue.identifier, reason: 'no Done state' }); return
      }
      const ok = await moveIssueToDone(issue)
      if (!ok) { skipped.push({ identifier: issue.identifier, reason: 'update failed' }); return }
      await commentOnIssue(issue, `Shipped in [${VERSION}](${RELEASE_URL || ''}). Auto-closed by the release ticket-sync.`)
      log(`  ✅ ${issue.identifier}: ${issue.stateName} → ${issue.doneName}`)
      moved.push({ identifier: issue.identifier }); return
    }

    // In-flight but not "Ready to Merge": comment on the ticket and collect it for
    // the #tech round-up so its owner closes it.
    await commentOnIssue(issue, `Shipped in [${VERSION}](${RELEASE_URL || ''}) but this ticket is still in "${issue.stateName}". If the work is complete, please move it to Done — it wasn't auto-closed because it wasn't in "Ready to Merge".`)
    log(`  📣 ${issue.identifier}: in "${issue.stateName}" — flagged for #tech`)
    nudged.push({ identifier: issue.identifier, stateName: issue.stateName, assigneeName: issue.assigneeName, url: issue.url })
  })

  log(`[linear-release-done] done — closed ${moved.length}, flagged ${nudged.length}, skipped ${skipped.length}, not-found ${notFound.length}`)
  await postSlack({ moved, nudged, skipped, notFound })
}

main().catch(err => { console.error('[linear-release-done] fatal:', err); process.exit(1) })
