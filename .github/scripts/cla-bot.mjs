// CLA check: everyone who has to sign CLA.md for an outside pull request signs it with one comment.
//
// .github/workflows/cla.yml loads this file from the trusted workflow revision, never from the pull
// request, and calls one of two entry points:
//   runClaCheck   reads the pull request and the ledger, then publishes the verdict
//   runClaSign    records the commenter's signature, then publishes the verdict
//
// The verdict is the `CLA` commit status on the pull request's head commit, plus a bot comment. The
// status belongs to the commit: when several open pull requests share it, all of them have to pass.
// Signatures live in signatures/v<version>/cla.json on the cla-signatures branch. A signature counts
// for one GitHub user ID, one repository ID, one agreement version and one SHA-256 of CLA.md, on every
// pull request of that repository. A published version's text never changes: new terms get a new
// version, and everyone signs again.
//
// A green status covers the accounts this script can check and nothing else. Co-authors, employers and
// other rights holders are for a maintainer to confirm before the merge.
//
// Anything unexpected (unlinked authors, a partial commit list, a missing or damaged ledger, an API
// error) leaves the status red. Nothing here creates the ledger, resets it or rewrites a signature.
//
// Consent is a new comment holding the exact line, never edited, read again right before the ledger
// write. GitHub cannot freeze a comment while Git is written, so a change made between that last read
// and the write comes too late. A workflow rerun never signs: post a new comment instead. A comment that
// a GitHub App posted in someone's name neither signs nor starts a check.

import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

export const CLA_VERSION = '1.0'
// The published text of CLA_VERSION. Terms cannot change without a new version and a new digest here.
export const PINNED_CLA_SHA256 = 'bd5e4cd5984f577b120d8bde762f607753e1df46745d25c1d5a9e25b561a312e'
export const SIGN_PHRASE = `I have read the Future AGI Contributor License Agreement (v${CLA_VERSION}) and I hereby sign it.`
export const CLA_PATH = 'CLA.md'
export const CLA_URL = 'https://github.com/future-agi/future-agi/blob/main/CLA.md'
export const LEDGER_BRANCH = 'cla-signatures'
export const LEDGER_PATH = `signatures/v${CLA_VERSION}/cla.json`
export const LEDGER_SCHEMA = 1
export const STATUS_CONTEXT = 'CLA'
export const COMMENT_MARKER = '<!-- futureagi-cla-bot -->'
// The account behind GITHUB_TOKEN on GitHub.com. The ID is fixed; a login can change.
export const GITHUB_ACTIONS_BOT_ID = 41898282
export const MAX_WRITE_ATTEMPTS = 5
// How often the ledger branch is read while it does not show this run's own signature yet.
export const MAX_BRANCH_READS = 5
// The `if:` of the CLA check job in cla.yml holds the same list and ignores case too.
export const RECHECK_BODIES = ['recheck', 'recheck ', ' recheck', 'recheck\n', 'recheck\r\n']
// The write may have gone through before the error, so recheck comes first.
export const LEDGER_ERROR_STATUS = 'CLA ledger could not be verified; comment recheck first, and re-post the signing line only if still listed as unsigned'
export const CHECK_ERROR_STATUS = 'CLA check error, no verdict; please comment recheck'
export const SUPERSEDED_STATUS = 'The CLA changed while this check ran; please comment recheck'

// The last pass can only confirm what an earlier one published.
const MAX_PASSES = 4
const PAGE_SIZE = 100
const MAX_COMMITS = 250
const MAX_LISTED = 50
const MAX_LISTED_PULLS = 5
const MAX_STATUS_LENGTH = 140
// GitHub reports maintain as write and triage as read here; both spellings are understood.
const WRITE_PERMISSIONS = new Set(['write', 'maintain', 'admin'])
const OTHER_PERMISSIONS = new Set(['read', 'triage', 'none'])

export class LedgerError extends Error {}

// The status is published, but a bot comment is not. The status stays as it is.
export class NotificationError extends Error {}

// The answer was still changing when the passes ran out, so there is none to stand behind.
export class UnstableError extends Error {}

// Ends a run on purpose, without a verdict.
class Stop extends Error {
  constructor(outcome, message) {
    super(message)
    this.outcome = outcome
  }
}

// ── Rules (pure) ──────────────────────────────────────────────────────────────

// Consent is the exact line and nothing else, apart from empty lines around it. Spaces and tabs count:
// an indented line is a Markdown code block. Prose, quotes and other versions never match.
export function isSignature(body) {
  if (typeof body !== 'string') return false
  const lines = body.split(/\r?\n/).filter(line => line !== '')
  return lines.length === 1 && lines[0] === SIGN_PHRASE
}

export const isRecheck = body => typeof body === 'string' && RECHECK_BODIES.includes(body.toLowerCase())

// A GitHub App can post in a person's name. GitHub then names the app on the comment, and the words are
// not taken for that person's own.
const isFromApp = comment => (comment?.performed_via_github_app ?? null) !== null

const digest = data => crypto.createHash('sha256').update(data).digest('hex')

export function describeCla(claText) {
  const version = /^Version (\d+\.\d+)[ \t]*\r?$/m.exec(claText ?? '')?.[1]
  if (version !== CLA_VERSION) throw new Error(`CLA.md is version ${version ?? 'unknown'}; this script expects ${CLA_VERSION}`)
  if (!claText.includes(SIGN_PHRASE)) throw new Error('CLA.md does not contain the signing line this script accepts')
  const sha256 = digest(claText)
  if (sha256 !== PINNED_CLA_SHA256) throw new Error(`CLA.md is not the published text of version ${CLA_VERSION}; new terms need a new version`)
  return { version, sha256 }
}

const isId = value => Number.isSafeInteger(value) && value > 0
const isText = value => typeof value === 'string' && value.trim().length > 0
const isSha = value => typeof value === 'string' && /^[0-9a-f]{40}$/.test(value)

function isTime(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$/.test(value)) return false
  const time = new Date(value)
  return !Number.isNaN(time.getTime()) && time.toISOString().slice(0, 19) === value.slice(0, 19)
}

// The link has to lead to the recorded comment on the recorded pull request of the recorded repository.
// That name is the one from the day of signing: a repository can be renamed, so repositoryId is what
// ties the record to this repository.
function isCommentLink(entry) {
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(entry.repository)) return false
  // A browser resolves "." and ".." away, so the link would lead somewhere else.
  if (entry.repository.split('/').some(part => part === '.' || part === '..')) return false
  const link = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/pull\/(\d+)#issuecomment-(\d+)$/.exec(entry.commentUrl)
  return link !== null && link[1].toLowerCase() === entry.repository.toLowerCase() &&
    link[2] === String(entry.pullRequestNumber) && link[3] === String(entry.commentId) &&
    new URL(entry.commentUrl).pathname.toLowerCase() === `/${entry.repository}/pull/${entry.pullRequestNumber}`.toLowerCase()
}

const isEntry = (entry, repositoryId) =>
  entry !== null && typeof entry === 'object' &&
  [entry.userId, entry.pullRequestNumber, entry.commentId].every(isId) &&
  [entry.login, entry.repository, entry.commentUrl].every(isText) &&
  isId(repositoryId) && entry.repositoryId === repositoryId &&
  entry.claVersion === CLA_VERSION && entry.signedPhrase === SIGN_PHRASE &&
  typeof entry.claSha256 === 'string' && /^[0-9a-f]{64}$/.test(entry.claSha256) &&
  isTime(entry.signedAt) && isCommentLink(entry)

export const emptyLedger = () => ({ schemaVersion: LEDGER_SCHEMA, claVersion: CLA_VERSION, signedContributors: [] })

export const serializeLedger = ledger => `${JSON.stringify(ledger, null, 2)}\n`

// Throws on anything that is not a complete, consistent ledger of this repository. One malformed or
// inconsistent record stops every use of the file, so it is neither counted nor added to. A well-formed
// record of another text (claSha256) is kept: hasSigned does not count it, and nobody else is affected.
export function parseLedger(text, repositoryId) {
  let ledger
  try {
    ledger = JSON.parse(text)
  } catch {
    throw new LedgerError(`${LEDGER_PATH} is not valid JSON`)
  }
  if (ledger?.schemaVersion !== LEDGER_SCHEMA || ledger.claVersion !== CLA_VERSION || !Array.isArray(ledger.signedContributors)) {
    throw new LedgerError(`${LEDGER_PATH} does not have the expected schema`)
  }
  const commentIds = new Set()
  ledger.signedContributors.forEach((entry, index) => {
    if (!isEntry(entry, repositoryId)) throw new LedgerError(`${LEDGER_PATH} entry ${index} is malformed or inconsistent`)
    // One comment is one person's signature of one text, and it is saved once.
    if (commentIds.has(entry.commentId)) throw new LedgerError(`${LEDGER_PATH} entry ${index} uses comment ${entry.commentId} again`)
    commentIds.add(entry.commentId)
  })
  return ledger
}

// cla: { version, sha256, repositoryId }
export const hasSigned = (entries, userId, cla) => entries.some(entry =>
  entry.userId === userId && entry.claVersion === cla.version && entry.claSha256 === cla.sha256 &&
  entry.signedPhrase === SIGN_PHRASE && entry.repositoryId === cla.repositoryId)

// signers: [{ id, login }], unresolvedCommits: [{ sha, name }], problems: [string]
export function evaluate({ signers, unresolvedCommits, problems, entries, cla }) {
  const signed = signers.filter(signer => hasSigned(entries, signer.id, cla))
  const unsigned = signers.filter(signer => !hasSigned(entries, signer.id, cla))
  const blocking = [...problems]
  if (!signers.length && !unresolvedCommits.length && !blocking.length) {
    blocking.push('No one who has to sign could be identified.')
  }
  const success = signers.length > 0 && !unsigned.length && !unresolvedCommits.length && !blocking.length
  return { state: success ? 'success' : 'failure', signed, unsigned, unresolvedCommits, problems: blocking }
}

// Git author names are free text from the pull request: show them as plain characters only. The
// zero-width space stops GitHub turning @name and #123 into mentions and references.
export function escapeMarkdown(value, max = 80) {
  const characters = [...String(value ?? '').replace(/[\p{C}\p{Z}\s]+/gu, ' ').trim()]
  const text = characters.length > max ? `${characters.slice(0, max).join('')}…` : characters.join('')
  return text.replace(/[!-/:-@[-`{-~]/g, '\\$&').replace(/[@#]/g, '$&\u200b')
}

// Real logins hold only these characters, which are safe as they are and must stay intact to mention.
const showLogin = login => (/^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(login) ? login : escapeMarkdown(login))

const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`

function showPulls(numbers) {
  const shown = numbers.slice(0, MAX_LISTED_PULLS).map(number => `#${number}`).join(', ')
  return numbers.length > MAX_LISTED_PULLS ? `${shown} and ${numbers.length - MAX_LISTED_PULLS} more` : shown
}

export function renderStatus(verdict) {
  if (verdict.state === 'success') return `CLA v${CLA_VERSION} signed by bot-checked accounts. Maintainer rights review required.`
  const reasons = []
  if (verdict.unsigned.length) reasons.push(`waiting for ${plural(verdict.unsigned.length, 'signature')}`)
  if (verdict.unresolvedCommits.length) reasons.push(`${plural(verdict.unresolvedCommits.length, 'commit')} without a linked GitHub account`)
  if (verdict.problems.length) reasons.push('a maintainer has to check this pull request')
  return `CLA v${CLA_VERSION}: ${reasons.join('; ')}`.slice(0, MAX_STATUS_LENGTH)
}

// results: [{ number, verdict }], one per pull request that shares the head commit, by number. The
// answer depends only on that set, so it is the same whichever pull request is checked last.
export function combine(results) {
  const holding = results.filter(result => result.verdict.state !== 'success').map(result => result.number)
  const state = holding.length ? 'failure' : 'success'
  const description = results.length === 1 || state === 'success'
    ? renderStatus(results[0].verdict)
    : `CLA v${CLA_VERSION}: several pull requests share this commit; not ready: ${showPulls(holding)}`
  return { state, description, results, holding }
}

function listed(items, render) {
  const lines = items.slice(0, MAX_LISTED).map(item => `- ${render(item)}`)
  if (items.length > MAX_LISTED) lines.push(`- and ${items.length - MAX_LISTED} more`)
  return lines
}

// others: the other pull requests with the same head commit; holding: those of them that are not ready.
export function renderComment(verdict, cla, claRevision, { others = [], holding = [] } = {}) {
  const url = /^[0-9a-f]{40}$/.test(claRevision ?? '')
    ? `https://github.com/future-agi/future-agi/blob/${claRevision}/CLA.md`
    : CLA_URL
  const terms = `Agreement: [CLA.md version ${cla.version}](${url}), SHA-256 \`${cla.sha256.slice(0, 12)}\`.`
  const shared = []
  if (others.length) {
    shared.push('', `The latest commit here is also the latest commit of ${showPulls(others)}. The \`CLA\` status belongs to the commit, so it turns green only when every one of these pull requests is ready.`)
    if (holding.length) shared.push(`Not ready yet: ${showPulls(holding)}. The check runs again by itself when one of these pull requests is closed. If the status still looks out of date, comment \`recheck\`.`)
  }

  if (verdict.state === 'success') {
    const thanks = holding.length
      ? '**All bot-checked accounts for this pull request have signed.** Another pull request still holds back the `CLA` status. Maintainer rights review is required.'
      : '✅ **CLA signed by bot-checked accounts.** Maintainer rights review is required. Thank you!'
    return [COMMENT_MARKER, thanks, '', terms, ...shared].join('\n')
  }

  const lines = [
    COMMENT_MARKER,
    '**Contributor License Agreement: action needed**',
    '',
    `${terms} This check covers personal signatures only. A maintainer makes the final check of all authors and owners before merge.`,
  ]
  if (verdict.unsigned.length) {
    // Everything a signer has to know comes before the line they are asked to post.
    lines.push(
      '', '**Waiting for a signature from:**', '',
      ...listed(verdict.unsigned, signer => `@${showLogin(signer.login)}`),
      '', 'You keep the rights you own. Future AGI may host, sell and re-license your work separately or in commercial products without payment. See Section 5 for its limited open-source promise.',
      '', `Sign personally once per repository and version — your signature also covers your other open pull requests in this repository. For employer, client or other owner rights, contact legal@futureagi.com privately before submitting. Never post authorization documents here. See [Signing for a company](${url}#signing-for-a-company).`,
      '', 'Identify co-authors and other owners. Disclose AI tools and extent of use. The bot cannot verify ownership or co-author trailers. Employment and contractor IP agreements with Future AGI or its Affiliates still control.',
      '', 'The bot skips requests opened by public organization members, by collaborators with write, maintain or admin access and by bots. It also omits bot authors and commit authors it confirms as public members or as such collaborators. Public membership is optional. For a missing signer or private help, contact legal@futureagi.com.',
      '', `Your comment, [signature record](${url}#what-is-recorded) and Git history are public and may be copied worldwide. Read the [Privacy Policy](https://futureagi.com/privacy/) before signing. Contact privacy@futureagi.com privately with concerns.`,
      '', 'Read and save the agreement. To sign, post this exact line alone as a new comment from your own account on this open pull request. An edit detected before saving can prevent recording.',
      '', '```text', SIGN_PHRASE, '```',
    )
  }
  if (verdict.signed.length) {
    lines.push('', `Already signed: ${verdict.signed.slice(0, MAX_LISTED).map(signer => showLogin(signer.login)).join(', ')}.`)
  }
  if (verdict.unresolvedCommits.length) {
    lines.push(
      '', '**These commits are not linked to a GitHub account, so we cannot tell who has to sign:**', '',
      ...listed(verdict.unresolvedCommits, commit => `\`${String(commit.sha).replace(/[^0-9a-f]/g, '').slice(0, 7)}\` by ${escapeMarkdown(commit.name) || 'an unnamed author'}`),
      '', 'The actual author should [add the commit email to their own GitHub account](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/adding-an-email-address-to-your-github-account) ' +
      'and comment `recheck`, or correct their own commit email and push again. Preserve true authorship. For private help contact legal@futureagi.com.',
    )
  }
  if (verdict.problems.length) {
    lines.push('', '**A maintainer has to check this pull request by hand:**', '', ...verdict.problems.map(problem => `- ${problem}`))
  }
  lines.push(...shared, '', 'Comment `recheck` to run this check again. For private help contact legal@futureagi.com.')
  return lines.join('\n')
}

// A person can paste the marker too: only GitHub Actions' own comment is ours to edit or delete.
export const isBotComment = (comment, actionsBotId = GITHUB_ACTIONS_BOT_ID) =>
  comment.user?.id === actionsBotId && comment.user?.type === 'Bot' &&
  typeof comment.body === 'string' && comment.body.startsWith(COMMENT_MARKER)

// Pull requests opened by bots, organization members and collaborators with write access are skipped.
// GitHub reports a member whose membership is private as a CONTRIBUTOR, so the repository permission is
// looked up for everyone else. When a skipped pull request carries an outside contributor's commits, a
// maintainer confirms that signature by hand. An opener GitHub does not name is never exempt.
async function isExemptOpener({ hasWriteAccess }, pr) {
  if (pr.user?.type === 'Bot' || ['MEMBER', 'OWNER'].includes(pr.author_association)) return true
  return isId(pr.user?.id) && await hasWriteAccess(pr.user)
}

// ── Run ───────────────────────────────────────────────────────────────────────

const wait = ms => new Promise(resolve => { setTimeout(resolve, ms) })

// What one workflow run knows.
//   headSha      the latest head commit it has seen; a closed pull request has none to answer for
//   skipped      whether its own pull request is open, but nobody has to sign for it
//   unverified   commits whose answer it has not confirmed by looking again
//   created      commit -> the newest status it created there itself: { id, state }
//   staleHeads   commits of the ledger branch that are older than the signature it saved
function startRun({ github, context, core, claText, claRevision, actionsBotId, sleep = wait }, number) {
  const { owner, repo } = context.repo
  return {
    github, core, owner, repo, number, claText, claRevision, actionsBotId, sleep,
    repositoryId: context.payload.repository?.id,
    isOrgMember: membershipLookup({ github, org: owner }),
    hasWriteAccess: writeAccessLookup({ github, owner, repo }),
    headSha: context.payload.action === 'closed' ? null : context.payload.pull_request?.head?.sha ?? null,
    skipped: false,
    unverified: new Set(),
    created: new Map(),
    staleHeads: new Set(),
    notificationError: null,
  }
}

function loadedCla(run) {
  run.claText ??= fs.readFileSync(path.join(process.env.GITHUB_WORKSPACE ?? '.', CLA_PATH), 'utf8')
  return run.claText
}

// A queued run or a rerun can hold an older CLA.md than the default branch does now.
async function isSuperseded(run) {
  const { github, owner, repo } = run
  const { data: repository } = await github.rest.repos.get({ owner, repo })
  const { data: file } = await github.rest.repos.getContent({ owner, repo, path: CLA_PATH, ref: repository.default_branch })
  if (Array.isArray(file) || file.type !== 'file' || file.encoding !== 'base64' || !isText(file.content)) {
    throw new Error(`${CLA_PATH} on the default branch could not be read`)
  }
  return digest(Buffer.from(file.content, 'base64')) !== digest(loadedCla(run))
}

// Called right before every signature, verdict and comment, after any slow reads: a run with old terms
// writes nothing more.
async function assertCurrentTerms(run) {
  if (await isSuperseded(run)) throw new Stop('superseded', `Superseded: ${CLA_PATH} on the default branch is newer than the one this run loaded.`)
}

async function loadTerms(run) {
  await assertCurrentTerms(run)
  if (!isId(run.repositoryId)) throw new Error('The event does not name the repository')
  run.cla = { ...describeCla(loadedCla(run)), repositoryId: run.repositoryId }
}

// ── Pull request ──────────────────────────────────────────────────────────────

async function getOpenPullRequest({ github, owner, repo }, number) {
  const { data: pr } = await github.rest.pulls.get({ owner, repo, pull_number: number })
  return pr.state === 'open' && !pr.merged ? pr : null
}

async function currentPullRequest(run) {
  const pr = await getOpenPullRequest(run, run.number)
  if (pr) run.headSha = pr.head.sha
  return pr
}

// The same, or null when nobody has to sign for it.
async function currentOutsidePullRequest(run) {
  const pr = await currentPullRequest(run)
  run.skipped = pr !== null && await isExemptOpener(run, pr)
  return run.skipped ? null : pr
}

// Only a 204 proves membership. With GITHUB_TOKEN that means public members; after any other answer,
// including an error, the repository permission below decides.
function membershipLookup({ github, org }) {
  const known = new Map()
  return async user => {
    if (!known.has(user.id)) {
      const member = await github.rest.orgs.checkMembershipForUser({ org, username: user.login })
        .then(response => response.status === 204, () => false)
      known.set(user.id, member)
    }
    return known.get(user.id)
  }
}

// Whether someone can write to this repository, asked once per login and run. It counts access through
// teams and the organization too, so it finds members whose membership is private. A 404 is someone who
// is not a collaborator. Any other failure or an unknown answer throws: it proves nothing either way.
function writeAccessLookup({ github, owner, repo }) {
  const known = new Map()
  return async user => {
    const username = user.login
    if (typeof username !== 'string' || !/^[A-Za-z0-9_-]+(?:\[bot\])?$/.test(username)) {
      throw new Error('GitHub gave an account without a valid login, so its repository permission could not be checked')
    }
    const key = username.toLowerCase()
    if (!known.has(key)) {
      const permission = await github.request('GET /repos/{owner}/{repo}/collaborators/{username}/permission', { owner, repo, username })
        .then(response => (response.status === 200 ? response.data?.permission : undefined), error => {
          if (error.status === 404) return 'none'
          throw new Error(`Could not check the repository permission of ${username}: ${error.status ?? 'no status'} ${error.message}`, { cause: error })
        })
      if (!WRITE_PERMISSIONS.has(permission) && !OTHER_PERMISSIONS.has(permission)) {
        throw new Error(`GitHub gave no usable repository permission for ${username}`)
      }
      known.set(key, WRITE_PERMISSIONS.has(permission))
    }
    return known.get(key)
  }
}

// The person who opened the pull request and every commit's primary author, by GitHub user ID. Bots,
// public organization members and collaborators with write access are not asked for their commits.
// Co-authored-by trailers are not read: a maintainer verifies all omitted authors and rights holders.
async function collectSigners({ github, owner, repo, isOrgMember, hasWriteAccess }, pr) {
  const commits = await github.paginate(github.rest.pulls.listCommits, { owner, repo, pull_number: pr.number, per_page: 100 })
  const signers = new Map()
  const unresolvedCommits = []
  const problems = []

  if (isId(pr.user?.id)) signers.set(pr.user.id, { id: pr.user.id, login: pr.user.login })
  else problems.push('The account that opened this pull request could not be identified.')

  for (const commit of commits) {
    const author = commit.author
    if (!isId(author?.id)) {
      unresolvedCommits.push({ sha: commit.sha, name: commit.commit?.author?.name })
    } else if (author.type !== 'Bot' && !signers.has(author.id) && !(await isOrgMember(author)) && !(await hasWriteAccess(author))) {
      signers.set(author.id, { id: author.id, login: author.login })
    }
  }

  // GitHub lists at most 250 commits of a pull request. Below that, a push between two pages can
  // repeat one commit and hide another.
  const uniqueShas = new Set(commits.map(commit => commit.sha))
  if (pr.commits > MAX_COMMITS) {
    problems.push(`This pull request has ${pr.commits} commits and GitHub lists only the first ${MAX_COMMITS}, so not every author could be checked. Split it into smaller pull requests.`)
  } else if (commits.length !== pr.commits || uniqueShas.size !== pr.commits || !uniqueShas.has(pr.head.sha)) {
    problems.push(`GitHub returned ${uniqueShas.size} of ${pr.commits} commits, so not every author could be checked. Comment \`recheck\`.`)
  }
  return { signers: [...signers.values()], unresolvedCommits, problems }
}

// The open outside pull requests whose head is this commit, by number. own is the run's own pull
// request as just read, or null: it takes part only while it is open on this commit. GitHub's commit
// lookup leaves out pull requests from forks, so the list of open pull requests is read as well.
async function pullRequestsOn(run, sha, own) {
  const { github, owner, repo } = run
  const found = [
    ...await github.paginate(github.rest.repos.listPullRequestsAssociatedWithCommit, { owner, repo, commit_sha: sha, per_page: PAGE_SIZE }),
    ...await github.paginate(github.rest.pulls.list, { owner, repo, state: 'open', sort: 'created', direction: 'asc', per_page: PAGE_SIZE }),
  ]
  const numbers = new Set(found
    .filter(item => item.state === 'open' && item.base?.repo?.id === run.repositoryId && item.head?.sha === sha && item.number !== run.number)
    .map(item => item.number))
  const pulls = own?.head.sha === sha ? [own] : []
  for (const number of numbers) {
    // Read again: the lists do not carry the commit count, and they can lag behind.
    const other = await getOpenPullRequest(run, number)
    if (other && other.head.sha === sha && !await isExemptOpener(run, other)) pulls.push(other)
  }
  return pulls.sort((a, b) => a.number - b.number)
}

// ── Ledger ────────────────────────────────────────────────────────────────────

const ledgerFailure = (action, error) => new LedgerError(`Could not ${action}: ${error.status ?? 'no status'} ${error.message}`, { cause: error })

async function readLedgerAt({ github, owner, repo, repositoryId }, commitSha) {
  let file
  try {
    ({ data: file } = await github.rest.repos.getContent({ owner, repo, path: LEDGER_PATH, ref: commitSha }))
  } catch (error) {
    if (error.status === 404) throw new LedgerError(`${LEDGER_PATH} is missing from ${LEDGER_BRANCH}; restore it, or finish the setup in cla.yml`)
    throw ledgerFailure('read the ledger', error)
  }
  if (Array.isArray(file) || file.type !== 'file' || !isText(file.sha)) throw new LedgerError(`${LEDGER_PATH} is not a file`)
  // The contents API leaves out the text of files over 1 MB; the blob API does not.
  const { data: blob } = await github.rest.git.getBlob({ owner, repo, file_sha: file.sha })
    .catch(cause => { throw ledgerFailure('read the ledger', cause) })
  if (blob.encoding !== 'base64') throw new LedgerError(`${LEDGER_PATH} came back in an unexpected encoding`)
  return { blobSha: file.sha, ledger: parseLedger(Buffer.from(blob.content, 'base64').toString('utf8'), repositoryId) }
}

// A missing branch is never taken for a first use: that would hide every signature it held.
async function readBranchHead({ github, owner, repo }) {
  try {
    const { data: ref } = await github.rest.git.getRef({ owner, repo, ref: `heads/${LEDGER_BRANCH}` })
    return ref.object.sha
  } catch (error) {
    if (error.status === 404) throw new LedgerError(`The ${LEDGER_BRANCH} branch is missing; restore it, or finish the setup in cla.yml`)
    throw ledgerFailure(`read the ${LEDGER_BRANCH} branch`, error)
  }
}

// The branch as it is now is the only authority: a maintainer may have corrected it since the last
// read. Right after this run saved a signature GitHub can still answer with the branch from before it.
// That answer is waited out, and never filled in from memory.
async function readLedger(run) {
  for (let read = 1; read <= MAX_BRANCH_READS; read++) {
    if (read > 1) await run.sleep(500 * 2 ** (read - 2))
    const commitSha = await readBranchHead(run)
    if (!run.staleHeads.has(commitSha)) return { commitSha, ...await readLedgerAt(run, commitSha) }
  }
  throw new LedgerError(`The ${LEDGER_BRANCH} branch still shows the ledger from before the signature was saved`)
}

// Appends one signature and reads it back from the saved commit. Someone who signed before is left as
// they are. The blob SHA makes each write conditional, so a concurrent signature causes a retry, never
// a loss. beforeWrite runs right before every write and throws when the signature must not be saved.
async function recordSignature(run, entry, beforeWrite) {
  const { github, owner, repo } = run
  const headsBefore = []
  let lastConflict
  for (let attempt = 1; attempt <= MAX_WRITE_ATTEMPTS; attempt++) {
    if (attempt > 1) await run.sleep(500 * 2 ** (attempt - 2) + Math.floor(Math.random() * 500))
    const current = await readLedger(run)
    if (hasSigned(current.ledger.signedContributors, entry.userId, run.cla)) return
    headsBefore.push(current.commitSha)

    const text = serializeLedger({ ...current.ledger, signedContributors: [...current.ledger.signedContributors, entry] })
    parseLedger(text, run.repositoryId)
    await beforeWrite()
    let saved
    try {
      ({ data: saved } = await github.rest.repos.createOrUpdateFileContents({
        owner,
        repo,
        branch: LEDGER_BRANCH,
        path: LEDGER_PATH,
        message: `chore(cla): record CLA v${entry.claVersion} signature`,
        content: Buffer.from(text, 'utf8').toString('base64'),
        sha: current.blobSha,
      }))
    } catch (error) {
      if (error.status !== 409 && error.status !== 422) throw ledgerFailure('save the signature', error)
      lastConflict = error
      continue
    }
    if (!isText(saved?.commit?.sha)) throw new LedgerError('GitHub did not name the commit that holds the signature')
    run.staleHeads = new Set(headsBefore)
    const { ledger } = await readLedgerAt(run, saved.commit.sha)
    const stored = ledger.signedContributors.find(item => item.commentId === entry.commentId)
    if (!stored || Object.keys(entry).some(field => stored[field] !== entry[field])) {
      throw new LedgerError('The saved ledger does not hold the signature as it was given')
    }
    return
  }
  throw new LedgerError(`Could not save the signature after ${MAX_WRITE_ATTEMPTS} attempts: ${lastConflict.message}`, { cause: lastConflict })
}

// ── Verdict ───────────────────────────────────────────────────────────────────

// The commit's newest CLA status, or null when it has none. The combined status holds the newest status
// of each context, over as many pages as it takes. A failed read throws: that is not "none".
async function latestStatus({ github, owner, repo }, sha) {
  for (let page = 1; ; page++) {
    const { data } = await github.rest.repos.getCombinedStatusForRef({ owner, repo, ref: sha, per_page: PAGE_SIZE, page })
    const found = data.statuses.find(status => status.context === STATUS_CONTEXT)
    if (found) return found
    if (data.statuses.length < PAGE_SIZE || page * PAGE_SIZE >= data.total_count) return null
  }
}

const isSameStatus = (status, { state, description }) => status?.state === state && status.description === description

// Remembers the ID GitHub gave the status: only that one is this run's own to take back later.
async function createStatus(run, sha, { state, description }) {
  const { github, owner, repo } = run
  const { data } = await github.rest.repos.createCommitStatus({ owner, repo, sha, state, context: STATUS_CONTEXT, description, target_url: CLA_URL })
  if (isId(data?.id)) run.created.set(sha, { id: data.id, state })
}

// GitHub keeps at most 1,000 statuses per commit and context, so an unchanged one is not sent again.
// When the current status cannot be read, sending it is the safe choice. stillTrue is asked after that
// read, right before the write. Returns false when it says no: then nothing was published.
async function publishVerdict(run, sha, head, stillTrue) {
  const latest = await latestStatus(run, sha).catch(() => null)
  if (isSameStatus(latest, head)) return true
  if (!await stillTrue()) return false
  await assertCurrentTerms(run)
  await createStatus(run, sha, head)
  return true
}

// Leaves one bot comment about the answer for one commit. Two runs can both find none and both create
// one, so the list is read again after creating: every run keeps the oldest and deletes the rest.
// Reading the list can take many pages, so the terms and the pull request are read again before each
// write. Once the pull request is closed, skipped or on another commit, this answer is not about it any
// more: nothing is written, and the run for its new head has the say. GitHub cannot make a comment
// depend on that read, so a change between it and the write comes too late.
async function upsertComment(run, { number, sha, body, create }) {
  const { github, owner, repo } = run
  const isStillAbout = async () => {
    await assertCurrentTerms(run)
    const pr = await getOpenPullRequest(run, number)
    return pr?.head.sha === sha && !await isExemptOpener(run, pr)
  }
  const listMine = async () => {
    const comments = await github.paginate(github.rest.issues.listComments, { owner, repo, issue_number: number, per_page: PAGE_SIZE })
    return comments.filter(comment => isBotComment(comment, run.actionsBotId)).sort((a, b) => a.id - b.id)
  }
  let mine = await listMine()
  if (!mine.length) {
    if (!create || !await isStillAbout()) return
    await github.rest.issues.createComment({ owner, repo, issue_number: number, body })
    mine = await listMine()
    if (!mine.length) return
  }
  const [canonical, ...duplicates] = mine
  if (canonical.body !== body) {
    if (!await isStillAbout()) return
    await github.rest.issues.updateComment({ owner, repo, comment_id: canonical.id, body })
  }
  for (const duplicate of duplicates) {
    if (!await isStillAbout()) return
    await github.rest.issues.deleteComment({ owner, repo, comment_id: duplicate.id })
      .catch(error => { if (error.status !== 404) throw error }) // another run deleted it first
  }
}

// The answer for one commit, or null when no open outside pull request has it as its head.
async function evaluateCommit(run, sha, own) {
  const pulls = await pullRequestsOn(run, sha, own)
  if (!pulls.length) return null
  const found = []
  for (const pr of pulls) found.push({ number: pr.number, ...await collectSigners(run, pr) })
  const { ledger } = await readLedger(run)
  return combine(found.map(({ number, ...people }) =>
    ({ number, verdict: evaluate({ ...people, entries: ledger.signedContributors, cla: run.cla }) })))
}

// Publishes the answer for the pull request's head commit, then looks again until nothing changes: a
// signature, a push or another pull request can arrive meanwhile, and two runs on one commit must not
// leave the older answer standing. The commit is what gets looked at again, not the pull request that
// started the run: when that one is closed or moves on, others can still be open on the commit.
async function reconcile(run, { createThanks = false } = {}) {
  const shown = new Map() // commit -> the answer this run last published there
  let result = { outcome: 'closed' }
  for (let pass = 1; pass <= MAX_PASSES; pass++) {
    const own = await currentOutsidePullRequest(run)
    const commits = new Set(run.unverified)
    if (own) commits.add(own.head.sha)
    let changed = false
    for (const sha of commits) {
      const head = await evaluateCommit(run, sha, own)
      await assertCurrentTerms(run)
      if (!head) {
        // Other runs answer for the commit from here on. If this pull request comes back to it, the
        // answer given before says nothing about the status it has by then.
        shown.delete(sha)
        run.unverified.delete(sha)
        continue
      }
      const answer = JSON.stringify(head.results)
      if (answer === shown.get(sha)) {
        run.unverified.delete(sha)
        continue
      }
      changed = true
      run.unverified.add(sha)
      // An approval also has to hold for the pull requests that are open on the commit right now.
      const stillTrue = async () => {
        if (head.state !== 'success') return true
        const pulls = await pullRequestsOn(run, sha, await currentOutsidePullRequest(run))
        return pulls.map(pr => pr.number).join() === head.results.map(item => item.number).join()
      }
      if (!await publishVerdict(run, sha, head, stillTrue)) continue
      shown.set(sha, answer)
      const mine = head.results.find(item => item.number === run.number)
      if (mine) result = { outcome: head.state, verdict: mine.verdict, holding: head.holding }
      await updateComments(run, sha, head, createThanks)
    }
    if (!changed) {
      if (run.notificationError) {
        throw new NotificationError('The CLA status is published, but a bot comment is not. Comment recheck to post it.', { cause: run.notificationError })
      }
      return result
    }
  }
  throw new UnstableError(`The answer was still changing after ${MAX_PASSES} passes`)
}

async function updateComments(run, sha, head, createThanks) {
  for (const item of head.results) {
    const others = head.results.map(other => other.number).filter(number => number !== item.number)
    try {
      await upsertComment(run, {
        number: item.number,
        sha,
        body: renderComment(item.verdict, run.cla, run.claRevision, { others, holding: others.filter(number => head.holding.includes(number)) }),
        // An automatic check stays quiet when everyone had signed before.
        create: head.state !== 'success' || (createThanks && item.number === run.number),
      })
    } catch (error) {
      if (error instanceof Stop) throw error
      run.core.error(`Could not update the bot comment on #${item.number}: ${error.message}`)
      run.notificationError = error
    }
  }
}

// ── Errors ────────────────────────────────────────────────────────────────────

// Replaces whatever status the head commit has, and every commit whose answer this run has not
// confirmed: after an error no earlier verdict is certain. Terms that cannot be read do not stop it.
// The head of a skipped pull request is left out: nothing is published for that one.
async function reportError(run, description) {
  const isObsolete = () => isSuperseded(run).catch(() => false)
  const status = { state: 'error', description }
  try {
    if (await isObsolete()) return await withdrawApprovals(run)
    const commits = new Set(run.unverified)
    if (!run.skipped) {
      const live = await getOpenPullRequest(run, run.number).catch(() => null)
      const headSha = live?.head.sha ?? run.headSha
      if (headSha) commits.add(headSha)
    }
    if (!commits.size) run.core.error('Could not publish the error status: the head commit is not known')
    for (const sha of commits) {
      try {
        if (isSameStatus(await latestStatus(run, sha).catch(() => null), status)) continue
        if (await isObsolete()) return await withdrawApprovals(run)
        await createStatus(run, sha, status)
      } catch (error) {
        run.core.error(`Could not publish the error status on ${sha}: ${error.message}`)
      }
    }
  } catch (error) {
    run.core.error(`Could not publish the error status: ${error.message}`)
  }
}

// The agreement can change between this run's last check and its status. An approval of the old terms
// is taken back only while the very status this run created is still the commit's newest one. A newer
// run's status, one that was there before, and one that cannot be read are left alone. A failed write
// does not keep the other approvals standing; it fails the job once all of them have been tried.
async function withdrawApprovals(run) {
  const failures = []
  for (const [sha, { id, state }] of [...run.created]) {
    if (state !== 'success') continue
    const latest = await latestStatus(run, sha).catch(error => {
      run.core.error(`Could not check whether the approval on ${sha} still stands: ${error.message}`)
      return null
    })
    if (latest?.id !== id) continue
    try {
      await createStatus(run, sha, { state: 'error', description: SUPERSEDED_STATUS })
    } catch (error) {
      run.core.error(`Could not take back the approval on ${sha}: ${error.message}`)
      failures.push(error)
    }
  }
  if (failures.length) throw new AggregateError(failures, `Could not take back ${failures.length} approval(s) given under the old ${CLA_PATH}`)
}

// The job fails as well: the status is for the contributor, the red run is for maintainers.
async function withErrorStatus(run, work, { signing = false } = {}) {
  try {
    return await work()
  } catch (error) {
    if (error instanceof Stop) {
      run.core.info(error.message)
      if (error.outcome === 'superseded') await withdrawApprovals(run)
      return { outcome: error.outcome, reason: error.message }
    }
    if (!(error instanceof NotificationError)) {
      const aboutLedger = error instanceof LedgerError || (signing && !(error instanceof UnstableError))
      await reportError(run, aboutLedger ? LEDGER_ERROR_STATUS : CHECK_ERROR_STATUS)
    }
    throw error
  }
}

const ignore = (core, reason) => {
  core.info(`Ignored: ${reason}.`)
  return { outcome: 'ignored', reason }
}

const SKIPPED_OPENER = 'the pull request was opened by a member, a collaborator with write access or a bot'

// The comment as it is now, or null when it was deleted.
async function readComment({ github, owner, repo }, id) {
  try {
    const { data } = await github.rest.issues.getComment({ owner, repo, comment_id: id })
    return data
  } catch (error) {
    if (error.status === 404) return null
    throw error
  }
}

// A closed pull request no longer holds back the others on its commit, so they get a new answer. Only
// the event names that commit: by now the pull request can be open again on another one. Nothing is
// published on the commit, not even an error, until another open outside pull request is known to have
// it. The status it has until then is never too green: it was given while more of them had to be ready.
async function includeClosedHead(run, sha) {
  if (isSha(sha) && (await pullRequestsOn(run, sha, null)).length) run.unverified.add(sha)
}

// ── Entry points ──────────────────────────────────────────────────────────────

export async function runClaCheck({ github, context, core, claText, claRevision = process.env.GITHUB_WORKFLOW_SHA, actionsBotId = GITHUB_ACTIONS_BOT_ID }) {
  const { payload } = context
  const isRequest = context.eventName === 'issue_comment'
  if (isRequest) {
    if (!payload.issue?.pull_request) return ignore(core, 'the comment is not on a pull request')
    if (payload.action !== 'created' || !isRecheck(payload.comment?.body)) return ignore(core, 'the comment is not a recheck request')
    if (isFromApp(payload.comment)) return ignore(core, 'the comment was posted through a GitHub App')
  } else if (payload.action === 'edited' && !payload.changes?.base) {
    return ignore(core, 'the edit did not change the base branch')
  }
  const run = startRun({ github, context, core, claText, claRevision, actionsBotId }, payload.pull_request?.number ?? payload.issue?.number)
  return withErrorStatus(run, async () => {
    const pr = await currentOutsidePullRequest(run)
    const isClosing = !isRequest && payload.action === 'closed'
    if (isClosing) await includeClosedHead(run, payload.pull_request?.head?.sha)
    if (!pr && !run.unverified.size) {
      if (run.skipped) return ignore(core, SKIPPED_OPENER)
      return ignore(core, isClosing ? 'no other open outside pull request has the commit' : 'the pull request is closed')
    }
    // A request that was deleted meanwhile still gets its check: it gives no consent.
    if (isRequest && isFromApp(await readComment(run, payload.comment.id))) return ignore(core, 'the comment was posted through a GitHub App')
    await loadTerms(run)
    // Someone who asks for a check gets an answer, also when an earlier run could not post its thanks.
    return reconcile(run, { createThanks: isRequest })
  })
}

// The github-script release in cla.yml does not put the attempt in its context; the runner's variable
// has it. Every source that names the attempt has to say exactly 1, and at least one has to name it.
function isFirstAttempt(context) {
  const named = [context.runAttempt, process.env.GITHUB_RUN_ATTEMPT].filter(value => value !== undefined && value !== null)
  return named.length > 0 && named.every(value => value === 1 || value === '1')
}

export async function runClaSign({
  github, context, core, claText, claRevision = process.env.GITHUB_WORKFLOW_SHA, actionsBotId = GITHUB_ACTIONS_BOT_ID,
  sleep,
}) {
  const { payload } = context
  const { comment, issue, repository } = payload
  if (context.eventName !== 'issue_comment' || payload.action !== 'created' || !issue?.pull_request) {
    return ignore(core, 'the event is not a new pull request comment')
  }
  if (!isSignature(comment?.body)) return ignore(core, 'the comment is not exactly the signing line')
  if (!isFirstAttempt(context)) return ignore(core, 'a rerun cannot sign; post the signing line as a new comment')
  if (!isTime(comment.created_at) || comment.updated_at !== comment.created_at) return ignore(core, 'the comment was edited')
  if (!isId(comment.user?.id) || comment.user.type === 'Bot') return ignore(core, 'the commenter is not a person')
  if (isFromApp(comment)) return ignore(core, 'the comment was posted through a GitHub App')

  const run = startRun({ github, context, core, claText, claRevision, actionsBotId, sleep }, issue.number)

  // The run may have waited in the queue or for a retry: the comment has to be there, untouched.
  const assertConsent = async () => {
    const live = await readComment(run, comment.id)
    const untouched = live && isSignature(live.body) && live.body === comment.body &&
      live.user?.id === comment.user.id &&
      live.created_at === comment.created_at && live.updated_at === live.created_at &&
      isText(issue.url) && live.issue_url === issue.url
    if (!untouched) throw new Stop('ignored', 'Ignored: the comment was deleted or edited.')
    if (isFromApp(live)) throw new Stop('ignored', 'Ignored: the comment was posted through a GitHub App.')
  }

  return withErrorStatus(run, async () => {
    const pr = await currentPullRequest(run)
    if (!pr) return ignore(core, 'the pull request is closed')
    if (await isExemptOpener(run, pr)) return ignore(core, SKIPPED_OPENER)
    await loadTerms(run)
    await assertConsent()

    const { signers } = await collectSigners(run, pr)
    if (!signers.some(signer => signer.id === comment.user.id)) return ignore(core, 'the commenter does not have to sign for this pull request')

    await recordSignature(run, {
      userId: comment.user.id,
      login: comment.user.login,
      claVersion: run.cla.version,
      claSha256: run.cla.sha256,
      signedPhrase: SIGN_PHRASE,
      repositoryId: repository.id,
      repository: repository.full_name,
      pullRequestNumber: issue.number,
      commentId: comment.id,
      commentUrl: comment.html_url,
      signedAt: comment.created_at,
    }, async () => {
      await assertCurrentTerms(run)
      await assertConsent()
    })
    return reconcile(run, { createThanks: true })
  }, { signing: true })
}
