// node --test .github/scripts/cla-bot.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import { readFileSync } from 'node:fs'
import {
  CHECK_ERROR_STATUS, CLA_PATH, CLA_VERSION, COMMENT_MARKER, GITHUB_ACTIONS_BOT_ID, LEDGER_ERROR_STATUS, LEDGER_PATH,
  MAX_BRANCH_READS, MAX_WRITE_ATTEMPTS, PINNED_CLA_SHA256, RECHECK_BODIES, SIGN_PHRASE, SUPERSEDED_STATUS,
  LedgerError, NotificationError, UnstableError, combine, describeCla, emptyLedger, escapeMarkdown, evaluate, hasSigned, isBotComment,
  isRecheck, isSignature, parseLedger, renderComment, renderStatus, runClaCheck, runClaSign, serializeLedger,
} from './cla-bot.mjs'

// The runner sets this for the self-test too. Each test names its own attempt.
delete process.env.GITHUB_RUN_ATTEMPT

const read = file => readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8')

const REPOSITORY_ID = 999
const CLA_TEXT = read('CLA.md')
const NEWER_CLA_TEXT = `${CLA_TEXT}\nOne more term.\n`
const CLA = { ...describeCla(CLA_TEXT), repositoryId: REPOSITORY_ID }
const REVISION = 'a'.repeat(40)

const alice = { id: 101, login: 'alice', type: 'User' }
const bob = { id: 102, login: 'bob', type: 'User' }
const carol = { id: 103, login: 'carol', type: 'User' }
const mallory = { id: 666, login: 'mallory', type: 'User' }
const dependabot = { id: 49699333, login: 'dependabot[bot]', type: 'Bot' }
const actionsBot = { id: 41898282, login: 'github-actions[bot]', type: 'Bot' }

const shaOf = n => n.toString(16).padStart(40, '0')
const commit = (n, author, { name = author?.login ?? 'nobody', message = 'fix: thing' } = {}) =>
  ({ sha: shaOf(n), author, commit: { message, author: { name, email: 'someone@example.com' } } })
const commitsBy = (count, author) => Array.from({ length: count }, (_, index) => commit(index + 1, author))

const linkTo = (id, number = 7) => `https://github.com/future-agi/future-agi/pull/${number}#issuecomment-${id}`
const issueUrl = number => `https://api.github.com/repos/future-agi/future-agi/issues/${number}`

const entryFor = (user, overrides = {}) => ({
  userId: user.id,
  login: user.login,
  claVersion: CLA_VERSION,
  claSha256: CLA.sha256,
  signedPhrase: SIGN_PHRASE,
  repositoryId: REPOSITORY_ID,
  repository: 'future-agi/future-agi',
  pullRequestNumber: 7,
  commentId: 5000 + user.id,
  commentUrl: linkTo(5000 + user.id),
  signedAt: '2027-01-02T00:00:00Z',
  ...overrides,
})
const ledgerWith = (...entries) => serializeLedger({ ...emptyLedger(), signedContributors: entries })

const httpError = (status, message = `HTTP ${status}`) => Object.assign(new Error(message), { status })

const NO_BRANCH = Symbol('no branch')
const NO_FILE = null

// An in-memory GitHub. Lists return one page at a time and only paginate() walks them, so code that
// reads a single page misses data here as it would on GitHub. `calls` holds every write in order and
// `log` every call, reads included. Hooks run first and can change the world or throw.
//   ledger       the file's text, NO_FILE or NO_BRANCH
//   others       more open pull requests: [{ number, opener, commits, pr }]
//   permissions  login -> a repository permission, an error to throw or a whole response; otherwise read
//   stored       what GitHub keeps of a ledger text it is given
function fakeGitHub({
  commits = [commit(1, alice)], opener = alice, pr = {}, others = [], comments = [], ledger = ledgerWith(),
  members = [], membershipError = 404, permissions = {}, associated = () => [], stored = text => text, hooks = {},
} = {}) {
  const calls = []
  const log = []
  const blobs = new Map()
  const snapshots = new Map()
  const statusLog = []
  let counter = 0
  let head = null

  const putBlob = text => {
    const sha = crypto.createHash('sha1').update(text).digest('hex')
    blobs.set(sha, text)
    return sha
  }
  const save = text => {
    head = `f${(++counter).toString(16).padStart(39, '0')}`
    snapshots.set(head, text === NO_FILE ? null : putBlob(text))
    return head
  }
  if (ledger !== NO_BRANCH) save(ledger)

  const pulls = new Map()
  const addPull = ({ number, opener: user, commits: list, pr: overrides = {} }) => pulls.set(number, {
    commits: list,
    pr: {
      number, state: 'open', merged: false, user, author_association: 'CONTRIBUTOR',
      base: { repo: { id: REPOSITORY_ID } }, head: { sha: list.at(-1)?.sha ?? shaOf(1), repo: { id: 12345 } }, commits: list.length, ...overrides,
    },
  })
  addPull({ number: 7, opener, commits, pr })
  for (const other of others) addPull(other)

  const world = {
    calls,
    log,
    comments,
    commits,
    pulls,
    statusLog,
    addPull,
    mainCla: CLA_TEXT,
    pr: pulls.get(7).pr,
    save,
    removeBranch: () => { head = null },
    ledgerText: () => (head && snapshots.get(head) ? blobs.get(snapshots.get(head)) : null),
    entries: () => JSON.parse(world.ledgerText() ?? '{"signedContributors":[]}').signedContributors,
    named: name => calls.filter(call => call.name === name).map(call => call.args),
    statuses: () => world.named('createCommitStatus'),
    botComments: (number = 7) => world.comments.filter(comment => isBotComment(comment) && numberOf(comment) === number),
  }

  const numberOf = comment => Number(comment.issue_url?.split('/').at(-1) ?? 7)
  const reading = (name, args) => {
    log.push({ name, args })
    hooks[name]?.(world, args)
  }
  const writing = (name, args) => {
    calls.push({ name, args })
    reading(name, args)
  }
  const page = (items, { per_page: size = 30, page: number = 1 }) => ({ data: structuredClone(items.slice((number - 1) * size, number * size)) })
  const base64 = text => Buffer.from(text).toString('base64')

  const rest = {
    pulls: {
      get: async args => {
        reading('getPull', args)
        return { data: structuredClone(pulls.get(args.pull_number).pr) }
      },
      // GitHub never lists more than 250 commits of a pull request.
      listCommits: async args => {
        reading('listCommits', args)
        return page(pulls.get(args.pull_number).commits.slice(0, 250), args)
      },
      list: async args => {
        reading('listPulls', args)
        assert.equal(args.state, 'open')
        return page([...pulls.values()].map(item => item.pr).filter(item => item.state === 'open'), args)
      },
    },
    issues: {
      listComments: async args => {
        reading('listComments', args)
        return page(world.comments.filter(comment => numberOf(comment) === args.issue_number), args)
      },
      getComment: async args => {
        reading('getComment', args)
        const found = world.comments.find(comment => comment.id === args.comment_id)
        if (!found) throw httpError(404)
        return { data: structuredClone(found) }
      },
      createComment: async args => {
        writing('createComment', args)
        world.comments.push({ id: 90000 + ++counter, user: actionsBot, body: args.body, issue_url: issueUrl(args.issue_number) })
      },
      updateComment: async args => {
        writing('updateComment', args)
        world.comments.find(comment => comment.id === args.comment_id).body = args.body
      },
      deleteComment: async args => {
        writing('deleteComment', args)
        const index = world.comments.findIndex(comment => comment.id === args.comment_id)
        if (index < 0) throw httpError(404)
        world.comments.splice(index, 1)
      },
    },
    orgs: {
      checkMembershipForUser: async ({ username }) => {
        if (members.includes(username)) return { status: 204 }
        throw httpError(membershipError)
      },
    },
    repos: {
      get: async args => {
        reading('getRepository', args)
        return { data: { default_branch: 'main' } }
      },
      // GitHub answers with an empty list for the head commit of a pull request from a fork.
      listPullRequestsAssociatedWithCommit: async args => {
        reading('listAssociated', args)
        return page(associated(world, args.commit_sha), args)
      },
      getCombinedStatusForRef: async args => {
        reading('getCombinedStatus', args)
        const newest = new Map()
        for (const status of statusLog) if (status.sha === args.ref && !newest.has(status.context)) newest.set(status.context, status)
        return { data: { total_count: newest.size, statuses: page([...newest.values()], args).data } }
      },
      createCommitStatus: async args => {
        assert.ok(args.description.length <= 140, args.description)
        writing('createCommitStatus', args)
        const id = ++counter
        statusLog.unshift({ id, ...args })
        hooks.afterStatus?.(world, args)
        return { data: { id } }
      },
      getContent: async args => {
        if (args.path === CLA_PATH) {
          reading('getActiveCla', args)
          assert.equal(args.ref, 'main')
          return { data: { type: 'file', sha: 'c'.repeat(40), encoding: 'base64', content: base64(world.mainCla) } }
        }
        assert.equal(args.path, LEDGER_PATH)
        reading('getLedger', args)
        const blobSha = snapshots.get(args.ref)
        if (!blobSha) throw httpError(404)
        return { data: { type: 'file', sha: blobSha } }
      },
      createOrUpdateFileContents: async args => {
        writing('saveLedger', args)
        if (!head) throw httpError(404)
        if (args.sha !== snapshots.get(head)) throw httpError(409, 'does not match')
        return { data: { commit: { sha: save(stored(Buffer.from(args.content, 'base64').toString('utf8'))) } } }
      },
    },
    git: {
      getRef: async args => {
        reading('getRef', args)
        if (!head) throw httpError(404)
        return { data: { object: { sha: head } } }
      },
      getBlob: async ({ file_sha: sha }) => ({ data: { encoding: 'base64', content: base64(blobs.get(sha)) } }),
    },
  }

  world.github = {
    rest,
    request: async (route, args) => {
      assert.equal(route, 'GET /repos/{owner}/{repo}/collaborators/{username}/permission')
      assert.deepEqual([args.owner, args.repo], ['future-agi', 'future-agi'])
      reading('getPermission', args)
      const answer = permissions[args.username] ?? 'read'
      if (answer instanceof Error) throw answer
      return typeof answer === 'string' ? { status: 200, data: { permission: answer } } : answer
    },
    paginate: async (method, params) => {
      const all = []
      for (let number = 1; ; number++) {
        const { data } = await method({ ...params, page: number })
        all.push(...data)
        if (data.length < (params.per_page ?? 30)) return all
      }
    },
  }
  return world
}

const core = { info() {}, warning() {}, error() {} }
const repo = { owner: 'future-agi', repo: 'future-agi' }
const repository = { id: REPOSITORY_ID, full_name: 'future-agi/future-agi' }
const common = { core, claText: CLA_TEXT, claRevision: REVISION, sleep: async () => {} }

// sha is the head commit the event names. It can be older than the pull request's head by now.
const check = (world, { number = 7, action = 'synchronize', changes, sha = world.pulls.get(number).pr.head.sha, ...options } = {}) => runClaCheck({
  ...common,
  github: world.github,
  context: {
    repo, eventName: 'pull_request_target',
    payload: { action, changes, pull_request: { number, head: { sha } }, repository },
  },
  ...options,
})

const commentContext = (comment, { number = 7, runAttempt = 1, ...payload } = {}) => ({
  repo,
  eventName: 'issue_comment',
  runAttempt,
  payload: { action: 'created', issue: { number, url: issueUrl(number), pull_request: {} }, comment, repository, ...payload },
})

const recheck = (world, body = 'recheck', options = {}) =>
  runClaCheck({ ...common, github: world.github, context: commentContext({ id: 1, user: bob, body }), ...options })

let commentId = 1000
function post(world, user, body = SIGN_PHRASE, number = 7) {
  const id = ++commentId
  const comment = {
    id, user, body, issue_url: issueUrl(number), html_url: linkTo(id, number),
    created_at: '2027-01-02T03:04:05Z', updated_at: '2027-01-02T03:04:05Z',
  }
  world.comments.push(comment)
  return comment
}

const sign = (world, user, body, { number = 7, ...options } = {}) =>
  runClaSign({ ...common, github: world.github, context: commentContext(structuredClone(post(world, user, body, number)), { number }), ...options })

// Holds the first call to one API method until `during` has finished, as if it happened meanwhile.
function interrupt(world, group, name, during) {
  const api = world.github.rest[group]
  const original = api[name]
  let pending = true
  api[name] = async args => {
    if (pending) {
      pending = false
      await during()
    }
    return original(args)
  }
}

const SIGNED_STATUS = 'CLA v1.0 signed by bot-checked accounts. Maintainer rights review required.'
const lastStatus = world => world.statuses().at(-1)
const states = world => world.statuses().map(status => status.state)
const thanked = world => world.comments.some(comment => /thank you/i.test(comment.body) && comment.user === actionsBot)

// ── Consent ──────────────────────────────────────────────────────────────────

test('only the exact line, alone in the comment, is a signature', () => {
  assert.equal(SIGN_PHRASE, 'I have read the Future AGI Contributor License Agreement (v1.0) and I hereby sign it.')
  for (const body of [SIGN_PHRASE, `${SIGN_PHRASE}\r\n`, `\r\n\r\n${SIGN_PHRASE}\n\n`]) assert.equal(isSignature(body), true, JSON.stringify(body))
  for (const body of [
    `    ${SIGN_PHRASE}`,
    `\n    ${SIGN_PHRASE}\n`,
    `\t${SIGN_PHRASE}`,
    ` ${SIGN_PHRASE}`,
    `${SIGN_PHRASE} `,
    `> ${SIGN_PHRASE}`,
    `\`${SIGN_PHRASE}\``,
    `"${SIGN_PHRASE}"`,
    `I will not post "${SIGN_PHRASE}" yet`,
    `${SIGN_PHRASE} Not really.`,
    `${SIGN_PHRASE}\n${SIGN_PHRASE}`,
    `${SIGN_PHRASE}\n\nrecheck`,
    SIGN_PHRASE.toLowerCase(),
    SIGN_PHRASE.replace('v1.0', 'v2.0'),
    SIGN_PHRASE.replace(' (v1.0)', ''),
    SIGN_PHRASE.slice(0, -1),
    'I have read the CLA Document and I hereby sign the CLA',
    '', null, undefined,
  ]) assert.equal(isSignature(body), false, JSON.stringify(body))
})

test('recheck is the single word, in any case, with the spacing the workflow lets through', () => {
  for (const body of [...RECHECK_BODIES, 'Recheck', 'RECHECK\n']) assert.equal(isRecheck(body), true, JSON.stringify(body))
  for (const body of ['please recheck', 'recheck please', 'recheck\nrecheck', ' recheck\n', '  recheck', '> recheck', '', null]) {
    assert.equal(isRecheck(body), false, JSON.stringify(body))
  }
})

test('a comment that only contains the line records nothing and changes nothing', async () => {
  for (const body of [`> ${SIGN_PHRASE}`, `    ${SIGN_PHRASE}`, `Should I post ${SIGN_PHRASE}`, SIGN_PHRASE.replace('v1.0', 'v0.9')]) {
    const world = fakeGitHub()
    assert.equal((await sign(world, alice, body)).outcome, 'ignored')
    assert.deepEqual(world.calls, [])
  }
})

test('recheck never collects consent from comments already on the pull request', async () => {
  const world = fakeGitHub()
  post(world, alice)
  assert.equal((await recheck(world)).outcome, 'failure')
  assert.deepEqual(world.entries(), [])
  assert.equal(lastStatus(world).state, 'failure')
})

test('a comment that is not exactly recheck does not run the check', async () => {
  const world = fakeGitHub()
  assert.equal((await recheck(world, 'please recheck')).outcome, 'ignored')
  assert.deepEqual(world.log, [])
})

test('a rerun never signs, even when the commenter became a commit author since', async () => {
  const world = fakeGitHub()
  const comment = structuredClone(post(world, mallory))
  const run = runAttempt => runClaSign({ ...common, github: world.github, context: commentContext(comment, { runAttempt }) })
  assert.match((await run(1)).reason, /does not have to sign/)

  world.commits.push(commit(2, mallory))
  Object.assign(world.pr, { head: { sha: shaOf(2) }, commits: 2 })
  for (const attempt of [2, '2', 3]) assert.match((await run(attempt)).reason, /rerun/)
  assert.deepEqual(world.calls, [])
  assert.deepEqual(world.entries(), [])

  assert.equal((await sign(world, mallory)).outcome, 'failure')
  assert.deepEqual(world.entries().map(entry => entry.userId), [mallory.id])
})

test('only a plain first attempt can sign, and the context and the runner have to agree on it', async () => {
  // [in the context, in the runner's variable, outcome]
  const cases = [
    [1, undefined, 'success'], ['1', undefined, 'success'], [undefined, '1', 'success'], [1, '1', 'success'], ['1', '1', 'success'],
    [undefined, undefined, 'ignored'], [undefined, '2', 'ignored'], [1, '2', 'ignored'], [2, '1', 'ignored'],
    ...['01', '1e0', ' 1', '1.0', '', 0, true, [1]].map(value => [value, undefined, 'ignored']),
    ...['01', '1e0', ' 1', ''].map(value => [undefined, value, 'ignored']),
  ]
  try {
    for (const [inContext, inRunner, outcome] of cases) {
      if (inRunner === undefined) delete process.env.GITHUB_RUN_ATTEMPT
      else process.env.GITHUB_RUN_ATTEMPT = inRunner
      const world = fakeGitHub()
      const context = commentContext(structuredClone(post(world, alice)))
      context.runAttempt = inContext
      const result = await runClaSign({ ...common, github: world.github, context })
      assert.equal(result.outcome, outcome, JSON.stringify([inContext, inRunner]))
      assert.equal(world.entries().length, outcome === 'success' ? 1 : 0)
    }
  } finally {
    delete process.env.GITHUB_RUN_ATTEMPT
  }
})

test('a comment that was edited, restored, moved or deleted is not a signature', async () => {
  const later = '2027-01-02T03:05:00Z'
  const changes = {
    'another body': comment => { comment.body = 'I changed my mind' },
    'edited and restored': comment => { comment.updated_at = later },
    'an extra empty line': comment => { comment.body += '\n' },
    'another author': comment => { comment.user = bob },
    'another creation time': comment => { Object.assign(comment, { created_at: later, updated_at: later }) },
    'another pull request': comment => { comment.issue_url = issueUrl(8) },
    deleted: (comment, world) => { world.comments.length = 0 },
  }
  for (const [name, change] of Object.entries(changes)) {
    const world = fakeGitHub({ commits: [commit(1, bob), commit(2, alice)] })
    const payload = structuredClone(post(world, alice))
    change(world.comments[0], world)
    assert.equal((await runClaSign({ ...common, github: world.github, context: commentContext(payload) })).outcome, 'ignored', name)
    assert.deepEqual(world.calls, [], name)
  }

  const world = fakeGitHub()
  const payload = structuredClone(post(world, alice))
  const run = (comment, extra) => runClaSign({ ...common, github: world.github, context: commentContext(comment, extra) })
  assert.equal((await run(payload, { action: 'edited' })).outcome, 'ignored')
  assert.equal((await run({ ...payload, updated_at: later })).outcome, 'ignored')
  assert.equal((await run({ ...payload, created_at: undefined, updated_at: undefined })).outcome, 'ignored')
  assert.deepEqual(world.log, [])
})

test('a comment withdrawn while a write is retried is not saved', async () => {
  const withdrawals = {
    deleted: world => { world.comments.length = 0 },
    'edited and restored': world => { world.comments[0].updated_at = '2027-01-02T03:05:00Z' },
  }
  for (const [name, withdraw] of Object.entries(withdrawals)) {
    const world = fakeGitHub({
      hooks: {
        saveLedger: state => {
          state.save(ledgerWith(entryFor(carol)))
          withdraw(state)
        },
      },
    })
    assert.equal((await sign(world, alice)).outcome, 'ignored', name)
    assert.deepEqual(world.calls.map(call => call.name), ['saveLedger'], name)
    assert.deepEqual(world.entries().map(entry => entry.userId), [carol.id], name)
  }
})

test('the comment is read again right before each write', async () => {
  let conflicts = 0
  const world = fakeGitHub({ hooks: { saveLedger: state => { if (conflicts++ === 0) state.save(ledgerWith(entryFor(carol))) } } })
  await sign(world, alice)
  const names = world.log.map(call => call.name)
  const writes = names.flatMap((name, index) => (name === 'saveLedger' ? [index] : []))
  assert.equal(writes.length, 2)
  for (const index of writes) assert.equal(names[index - 1], 'getComment')
})

const SOME_APP = { id: 123, slug: 'some-app' }

test('a comment posted through a GitHub App never signs, whether the event or the live comment says so', async () => {
  const inEvent = fakeGitHub()
  const marked = post(inEvent, alice)
  marked.performed_via_github_app = SOME_APP
  const fromEvent = await runClaSign({ ...common, github: inEvent.github, context: commentContext(structuredClone(marked)) })
  assert.equal(fromEvent.outcome, 'ignored')
  assert.match(fromEvent.reason, /through a GitHub App/)
  assert.deepEqual(inEvent.log, [])

  const onlyLive = fakeGitHub()
  const payload = structuredClone(post(onlyLive, alice))
  onlyLive.comments[0].performed_via_github_app = SOME_APP
  const fromLive = await runClaSign({ ...common, github: onlyLive.github, context: commentContext(payload) })
  assert.equal(fromLive.outcome, 'ignored')
  assert.match(fromLive.reason, /through a GitHub App/)
  assert.deepEqual(onlyLive.calls, [])
  assert.deepEqual(onlyLive.entries(), [])

  // The read right before a retried write counts as well.
  const retried = fakeGitHub({
    hooks: {
      saveLedger: state => {
        state.save(ledgerWith(entryFor(carol)))
        state.comments[0].performed_via_github_app = SOME_APP
      },
    },
  })
  assert.equal((await sign(retried, alice)).outcome, 'ignored')
  assert.deepEqual(retried.calls.map(call => call.name), ['saveLedger'])
  assert.deepEqual(retried.entries().map(entry => entry.userId), [carol.id])

  // GitHub sends null for a comment that a person posted directly.
  const direct = fakeGitHub()
  const own = post(direct, alice)
  own.performed_via_github_app = null
  assert.equal((await runClaSign({ ...common, github: direct.github, context: commentContext(structuredClone(own)) })).outcome, 'success')
})

test('a comment posted through a GitHub App never starts a recheck, whether the event or the live comment says so', async () => {
  const request = (world, comment) => runClaCheck({ ...common, github: world.github, context: commentContext(comment) })

  const inEvent = fakeGitHub()
  const fromEvent = await request(inEvent, { ...post(inEvent, bob, 'recheck'), performed_via_github_app: SOME_APP })
  assert.equal(fromEvent.outcome, 'ignored')
  assert.match(fromEvent.reason, /through a GitHub App/)
  assert.deepEqual(inEvent.log, [])

  const onlyLive = fakeGitHub()
  const payload = structuredClone(post(onlyLive, bob, 'recheck'))
  onlyLive.comments[0].performed_via_github_app = SOME_APP
  const fromLive = await request(onlyLive, payload)
  assert.equal(fromLive.outcome, 'ignored')
  assert.match(fromLive.reason, /through a GitHub App/)
  assert.deepEqual(onlyLive.calls, [])

  const direct = fakeGitHub()
  const own = post(direct, bob, 'recheck')
  own.performed_via_github_app = null
  assert.equal((await request(direct, structuredClone(own))).outcome, 'failure')
  assert.deepEqual(states(direct), ['failure'])

  // A comment that cannot be read is not taken for a person's own.
  const unreadable = fakeGitHub({ ledger: ledgerWith(entryFor(alice)), hooks: { getComment: () => { throw httpError(500) } } })
  await assert.rejects(request(unreadable, structuredClone(post(unreadable, bob, 'recheck'))), /500/)
  assert.deepEqual(states(unreadable), ['error'])
})

test('only a person who has to sign this pull request can sign', async () => {
  for (const user of [mallory, { ...alice, type: 'Bot' }]) {
    const world = fakeGitHub()
    assert.equal((await sign(world, user)).outcome, 'ignored')
    assert.deepEqual(world.calls, [])
  }
})

test('closed and merged pull requests are left alone', async () => {
  for (const pr of [{ state: 'closed' }, { state: 'closed', merged: true }]) {
    const world = fakeGitHub({ pr })
    assert.equal((await sign(world, alice)).outcome, 'ignored')
    assert.equal((await recheck(world)).outcome, 'ignored')
    assert.deepEqual(world.calls, [])
    assert.deepEqual(world.entries(), [])
  }
})

test('pull requests opened by members and bots are skipped', async () => {
  for (const options of [{ pr: { author_association: 'MEMBER' } }, { pr: { author_association: 'OWNER' } }, { opener: dependabot }]) {
    const world = fakeGitHub({ ...options, commits: [commit(1, bob)] })
    assert.equal((await check(world)).outcome, 'ignored')
    assert.match((await sign(world, bob)).reason, /opened by a member, a collaborator with write access or a bot/)
    assert.deepEqual(world.calls, [])
    assert.deepEqual(world.entries(), [])
    // What the event already says needs no lookup.
    assert.equal(world.log.some(call => call.name === 'getPermission'), false)
  }
  // The word COLLABORATOR says nothing about the level of access.
  const collaborator = fakeGitHub({ pr: { author_association: 'COLLABORATOR' } })
  assert.equal((await check(collaborator)).outcome, 'failure')
})

test('a CONTRIBUTOR who can write to the repository is skipped as an opener, without a status or a comment', async () => {
  for (const permission of ['write', 'maintain', 'admin']) {
    const world = fakeGitHub({ commits: [commit(1, bob)], permissions: { alice: permission } })
    assert.equal(world.pr.author_association, 'CONTRIBUTOR')
    for (const action of ['opened', 'reopened', 'synchronize']) assert.equal((await check(world, { action })).outcome, 'ignored', permission)
    assert.match((await recheck(world)).reason, /a collaborator with write access/)
    assert.match((await sign(world, bob)).reason, /a collaborator with write access/)
    assert.deepEqual(world.calls, [], permission)
    assert.deepEqual(world.entries(), [], permission)
  }
})

test('a CONTRIBUTOR who cannot write to the repository has to sign as an opener', async () => {
  for (const answer of ['read', 'triage', 'none', httpError(404)]) {
    const world = fakeGitHub({ permissions: { alice: answer } })
    const { outcome, verdict } = await check(world)
    assert.equal(outcome, 'failure', String(answer))
    assert.deepEqual(verdict.unsigned, [{ id: alice.id, login: 'alice' }])
    assert.deepEqual(states(world), ['failure'])
    assert.match(world.botComments()[0].body, /- @alice\n/)
  }
})

// ── Who has to sign ──────────────────────────────────────────────────────────

test('the opener has to sign even without a commit of their own', async () => {
  const world = fakeGitHub({ opener: alice, commits: [commit(1, bob)], ledger: ledgerWith(entryFor(bob)) })
  const { outcome, verdict } = await check(world)
  assert.equal(outcome, 'failure')
  assert.deepEqual(verdict.unsigned, [{ id: alice.id, login: 'alice' }])
  assert.deepEqual(verdict.signed, [{ id: bob.id, login: 'bob' }])
})

test('commits past the first page are read', async () => {
  const commits = commitsBy(150, alice)
  commits[120] = commit(121, bob)
  const world = fakeGitHub({ commits, ledger: ledgerWith(entryFor(alice)) })
  const { outcome, verdict } = await check(world)
  assert.equal(outcome, 'failure')
  assert.deepEqual(verdict.unsigned.map(signer => signer.login), ['bob'])
  assert.deepEqual(verdict.problems, [])
})

test('250 commits can be checked; 251 fail closed', async () => {
  const most = fakeGitHub({ commits: commitsBy(250, alice), ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(most)).outcome, 'success')

  const tooMany = fakeGitHub({ commits: commitsBy(251, alice), ledger: ledgerWith(entryFor(alice)) })
  const { outcome, verdict } = await check(tooMany)
  assert.equal(outcome, 'failure')
  assert.equal(verdict.problems.length, 1)
  assert.match(verdict.problems[0], /251 commits/)
  assert.equal(thanked(tooMany), false)
})

test('a commit list with a repeated commit, a wrong count or no head commit fails closed', async () => {
  const repeated = commitsBy(150, alice)
  repeated[100] = repeated[99]
  const cases = [
    [{ commits: repeated }, /149 of 150 commits/],
    [{ commits: commitsBy(2, alice), pr: { commits: 3 } }, /2 of 3 commits/],
    [{ commits: commitsBy(3, alice), pr: { commits: 2 } }, /3 of 2 commits/],
    [{ commits: commitsBy(2, alice), pr: { head: { sha: shaOf(99) } } }, /2 of 2 commits/],
  ]
  for (const [options, message] of cases) {
    const world = fakeGitHub({ ...options, ledger: ledgerWith(entryFor(alice)) })
    const { outcome, verdict } = await check(world)
    assert.equal(outcome, 'failure')
    assert.match(verdict.problems[0], message)
  }
})

test('a signature follows the user ID, not the login', async () => {
  const renamed = { ...alice, login: 'alice-renamed' }
  const kept = fakeGitHub({ opener: renamed, commits: [commit(1, renamed)], ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(kept)).outcome, 'success')

  const reused = { ...mallory, login: 'alice' }
  const taken = fakeGitHub({ opener: reused, commits: [commit(1, reused)], ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(taken)).outcome, 'failure')
})

test('bots and Co-authored-by trailers add no signer', async () => {
  const world = fakeGitHub({
    commits: [
      commit(1, dependabot),
      commit(2, alice, { message: 'feat: thing\n\nCo-authored-by: Some Assistant <assistant@example.com>\nCo-authored-by: bob <bob@example.com>' }),
    ],
    ledger: ledgerWith(entryFor(alice)),
  })
  const { outcome, verdict } = await check(world)
  assert.equal(outcome, 'success')
  assert.deepEqual(verdict.signed.map(signer => signer.login), ['alice'])

  // A co-author named only in a trailer is for a maintainer to clear: the bot cannot take the signature.
  assert.match((await sign(world, bob)).reason, /does not have to sign/)
  assert.deepEqual(world.entries().map(entry => entry.userId), [alice.id])
})

test('a public organization member who authored a commit is not asked; any other answer asks', async () => {
  const commits = [commit(1, bob), commit(2, alice)]
  const member = fakeGitHub({ commits, members: ['bob'], ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(member)).outcome, 'success')
  for (const membershipError of [302, 403, 404, 500]) {
    const world = fakeGitHub({ commits, membershipError, ledger: ledgerWith(entryFor(alice)) })
    const { outcome, verdict } = await check(world)
    assert.equal(outcome, 'failure', String(membershipError))
    assert.deepEqual(verdict.unsigned.map(signer => signer.login), ['bob'])
  }
})

test('a commit author who can write to the repository is not asked; the outside opener still is', async () => {
  for (const permission of ['write', 'maintain', 'admin']) {
    for (const membershipError of [404, 500]) {
      const world = fakeGitHub({ commits: [commit(1, bob), commit(2, alice)], membershipError, permissions: { bob: permission } })
      const { outcome, verdict } = await check(world)
      assert.equal(outcome, 'failure', permission)
      assert.deepEqual(verdict.unsigned.map(signer => signer.login), ['alice'])
      assert.doesNotMatch(world.botComments()[0].body, /@bob/)
      assert.match((await sign(world, bob)).reason, /does not have to sign/)
      assert.equal((await sign(world, alice)).outcome, 'success')
      assert.deepEqual(world.entries().map(entry => entry.userId), [alice.id])
    }
  }
  for (const answer of ['read', 'triage', 'none', httpError(404)]) {
    const world = fakeGitHub({ commits: [commit(1, bob), commit(2, alice)], permissions: { bob: answer }, ledger: ledgerWith(entryFor(alice)) })
    assert.deepEqual((await check(world)).verdict.unsigned.map(signer => signer.login), ['bob'], String(answer))
  }
})

test('a permission lookup without a clear answer is an error and never an exemption', async () => {
  const unclear = {
    forbidden: httpError(403),
    'a server error': httpError(500),
    'no connection': new Error('socket hang up'),
    'another success status': { status: 202, data: { permission: 'admin' } },
    'no body': { status: 200 },
    'no permission': { status: 200, data: {} },
    'a permission that is not text': { status: 200, data: { permission: ['admin'] } },
    'an unknown permission': { status: 200, data: { permission: 'superuser' } },
  }
  const everyone = ledgerWith(entryFor(alice), entryFor(bob))
  for (const [name, answer] of Object.entries(unclear)) {
    const places = {
      'the opener': { permissions: { alice: answer } },
      'a commit author': { commits: [commit(1, bob), commit(2, alice)], permissions: { bob: answer } },
      'the opener of another pull request on the commit': { others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }], permissions: { bob: answer } },
    }
    for (const [place, options] of Object.entries(places)) {
      // Even with every signature there, the answer is not green.
      const world = fakeGitHub({ ...options, ledger: everyone })
      await assert.rejects(check(world), /permission/, `${name}, ${place}`)
      assert.deepEqual(world.statuses().map(status => [status.state, status.description]), [['error', CHECK_ERROR_STATUS]], `${name}, ${place}`)
      assert.equal(world.botComments().length, 0)
    }
    const signing = fakeGitHub({ permissions: { alice: answer } })
    await assert.rejects(sign(signing, alice), /permission/, name)
    assert.deepEqual(states(signing), ['error'], name)
    assert.equal(signing.named('saveLedger').length, 0, name)
  }
})

test('a login that is not one is never sent to the permission lookup', async () => {
  for (const login of [undefined, '', 'a/b', '../admin', 'alice?x=1']) {
    const world = fakeGitHub({ opener: { ...alice, login } })
    await assert.rejects(check(world), /valid login/, String(login))
    assert.deepEqual(states(world), ['error'])
    assert.equal(world.log.some(call => call.name === 'getPermission'), false)
  }
})

test('each login is looked up once per run', async () => {
  const authors = [carol, { ...carol, login: 'Carol' }, bob]
  const commits = Array.from({ length: 60 }, (_, index) => commit(index + 1, index === 59 ? alice : authors[index % authors.length]))
  const world = fakeGitHub({
    commits,
    others: [{ number: 8, opener: alice, commits: [commit(60, alice)] }],
    permissions: { carol: 'write' },
    ledger: ledgerWith(entryFor(alice), entryFor(bob)),
  })
  assert.equal((await check(world)).outcome, 'success')
  const lookedUp = () => world.log.filter(call => call.name === 'getPermission').map(call => call.args.username).sort()
  assert.deepEqual(lookedUp(), ['alice', 'bob', 'carol'])

  // Nothing is carried over to the next run: access can change.
  await check(world)
  assert.deepEqual(lookedUp(), ['alice', 'alice', 'bob', 'bob', 'carol', 'carol'])
})

test('a commit without a linked account fails closed and explains the fix', async () => {
  for (const author of [null, {}]) {
    const world = fakeGitHub({ commits: [commit(0xabc1234, author, { name: 'alice' }), commit(2, alice)], ledger: ledgerWith(entryFor(alice)) })
    const { outcome, verdict } = await check(world)
    assert.equal(outcome, 'failure')
    assert.deepEqual(verdict.unresolvedCommits, [{ sha: shaOf(0xabc1234), name: 'alice' }])
    assert.match(lastStatus(world).description, /1 commit without a linked GitHub account/)
    assert.match(world.botComments()[0].body, /The actual author should \[add the commit email to their own GitHub account\]\(https:/)
    assert.match(world.botComments()[0].body, /Preserve true authorship\./)
    assert.equal(thanked(world), false)
  }
})

test('signing on a pull request with an unlinked commit is saved but stays red', async () => {
  const world = fakeGitHub({ commits: [commit(1, null), commit(2, alice)] })
  assert.equal((await sign(world, alice)).outcome, 'failure')
  assert.deepEqual(world.entries().map(entry => entry.userId), [alice.id])
  assert.equal(thanked(world), false)
})

test('an empty set of signers fails closed', async () => {
  const verdict = evaluate({ signers: [], unresolvedCommits: [], problems: [], entries: [entryFor(alice)], cla: CLA })
  assert.equal(verdict.state, 'failure')
  assert.equal(verdict.problems.length, 1)

  const world = fakeGitHub({ opener: null, commits: [commit(1, dependabot)] })
  assert.equal((await check(world)).outcome, 'failure')
  assert.equal(lastStatus(world).state, 'failure')
})

// ── Terms ────────────────────────────────────────────────────────────────────

test('a signature counts only for the same version, text, line and repository', () => {
  assert.equal(hasSigned([entryFor(alice)], alice.id, CLA), true)
  assert.equal(hasSigned([entryFor(alice)], bob.id, CLA), false)
  for (const overrides of [{ claVersion: '0.9' }, { claSha256: 'b'.repeat(64) }, { signedPhrase: 'No.' }, { repositoryId: 1000 }]) {
    assert.equal(hasSigned([entryFor(alice, overrides)], alice.id, CLA), false)
  }
})

test('a signature for another text of the agreement is kept but does not count', async () => {
  const old = entryFor(alice, { claSha256: 'b'.repeat(64) })
  const world = fakeGitHub({ ledger: ledgerWith(old) })
  assert.equal((await check(world)).outcome, 'failure')
  assert.equal((await sign(world, alice)).outcome, 'success')
  assert.equal(world.entries().length, 2)
  assert.deepEqual(world.entries()[0], old)
})

test('an agreement that is not the published text of this version stops both jobs', async () => {
  const otherVersion = CLA_TEXT.replace('Version 1.0', 'Version 1.1')
  assert.throws(() => describeCla(otherVersion), /version 1\.1/)
  assert.throws(() => describeCla('No header'), /unknown/)
  assert.throws(() => describeCla('Version 1.0\n'), /signing line/)
  assert.throws(() => describeCla(NEWER_CLA_TEXT), /not the published text/)

  for (const [claText, message] of [[otherVersion, /version 1\.1/], [NEWER_CLA_TEXT, /not the published text/]]) {
    for (const [run, description] of [[check, CHECK_ERROR_STATUS], [(world, options) => sign(world, alice, SIGN_PHRASE, options), LEDGER_ERROR_STATUS]]) {
      const world = fakeGitHub()
      world.mainCla = claText
      await assert.rejects(run(world, { claText }), message)
      assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
      assert.deepEqual([lastStatus(world).state, lastStatus(world).description], ['error', description])
    }
  }
})

test('a run with an older agreement than the default branch leaves no trace', async () => {
  for (const ledger of [ledgerWith(entryFor(alice)), ledgerWith(), NO_BRANCH]) {
    const world = fakeGitHub({ ledger })
    world.mainCla = NEWER_CLA_TEXT
    world.statusLog.unshift({ sha: shaOf(1), context: 'CLA', state: 'failure', description: 'CLA v2.0: waiting for 1 signature' })
    assert.equal((await check(world)).outcome, 'superseded')
    assert.equal((await recheck(world)).outcome, 'superseded')
    assert.equal((await sign(world, alice)).outcome, 'superseded')
    assert.deepEqual(world.calls, [])
  }
})

test('an error in a run with an older agreement does not replace the newer result', async () => {
  const world = fakeGitHub({
    hooks: {
      getRef: state => {
        state.mainCla = NEWER_CLA_TEXT
        throw httpError(500)
      },
    },
  })
  await assert.rejects(check(world), LedgerError)
  assert.deepEqual(world.calls, [])
})

test('an agreement that changes during a write retry stops the signature', async () => {
  const world = fakeGitHub({
    hooks: {
      saveLedger: state => {
        state.save(ledgerWith(entryFor(carol)))
        state.mainCla = NEWER_CLA_TEXT
      },
    },
  })
  assert.equal((await sign(world, alice)).outcome, 'superseded')
  assert.deepEqual(world.calls.map(call => call.name), ['saveLedger'])
  assert.deepEqual(world.entries().map(entry => entry.userId), [carol.id])
})

test('an agreement that changes right after an approval takes the approval back, but not a newer result', async () => {
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)), hooks: { afterStatus: state => { state.mainCla = NEWER_CLA_TEXT } } })
  assert.equal((await check(world)).outcome, 'superseded')
  assert.deepEqual(world.statuses().map(status => [status.state, status.sha]), [['success', shaOf(1)], ['error', shaOf(1)]])
  assert.equal(lastStatus(world).description, SUPERSEDED_STATUS)

  const overtaken = fakeGitHub({
    ledger: ledgerWith(entryFor(alice)),
    hooks: {
      afterStatus: state => {
        state.mainCla = NEWER_CLA_TEXT
        state.statusLog.unshift({ sha: shaOf(1), context: 'CLA', state: 'failure', description: 'CLA v2.0: waiting for 1 signature' })
      },
    },
  })
  assert.equal((await check(overtaken)).outcome, 'superseded')
  assert.deepEqual(states(overtaken), ['success'])
})

test('only the approval this run created is taken back, and only while it is the newest status', async () => {
  const signed = ledgerWith(entryFor(alice))
  const newTerms = state => { state.mainCla = NEWER_CLA_TEXT }

  // The same words from another run: the ID tells them apart. It arrives with the read that precedes the write.
  let arrived = false
  const overtaken = fakeGitHub({
    ledger: signed,
    hooks: {
      afterStatus: newTerms,
      getCombinedStatus: state => {
        if (arrived || !state.statuses().length) return
        arrived = true
        state.statusLog.unshift({ ...state.statusLog[0], id: 99999 })
      },
    },
  })
  assert.equal((await check(overtaken)).outcome, 'superseded')
  assert.equal(arrived, true)
  assert.deepEqual(states(overtaken), ['success'])

  // An approval that was there before belongs to another run.
  const found = fakeGitHub({ ledger: signed, hooks: { listComments: newTerms } })
  found.statusLog.unshift({ id: 99999, sha: shaOf(1), context: 'CLA', state: 'success', description: SIGNED_STATUS })
  assert.equal((await check(found)).outcome, 'superseded')
  assert.deepEqual(found.calls, [])

  // A status that cannot be read is not taken for our own.
  const unreadable = fakeGitHub({
    ledger: signed,
    hooks: { afterStatus: newTerms, getCombinedStatus: state => { if (state.statuses().length) throw httpError(500) } },
  })
  assert.equal((await check(unreadable)).outcome, 'superseded')
  assert.deepEqual(states(unreadable), ['success'])
})

test('withdrawal continues to J after a failed error write on H', async () => {
  const errors = []
  const world = fakeGitHub({
    ledger: ledgerWith(entryFor(alice)),
    hooks: {
      afterStatus: (state, args) => {
        if (args.state !== 'success') return
        if (args.sha === shaOf(1)) {
          state.commits.push(commit(2, alice))
          Object.assign(state.pr, { head: { sha: shaOf(2) }, commits: 2 })
        } else {
          state.mainCla = NEWER_CLA_TEXT
        }
      },
      createCommitStatus: (_, args) => {
        if (args.state === 'error' && args.sha === shaOf(1)) throw httpError(500)
      },
    },
  })
  await assert.rejects(check(world, { core: { ...core, error: message => errors.push(message) } }), /Could not take back 1 approval/)
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [
    [shaOf(1), 'success'], [shaOf(2), 'success'], [shaOf(1), 'error'], [shaOf(2), 'error'],
  ])
  assert.equal(world.statusLog.find(status => status.sha === shaOf(1)).state, 'success')
  const newest = world.statusLog.find(status => status.sha === shaOf(2))
  assert.deepEqual([newest.state, newest.description], ['error', SUPERSEDED_STATUS])
  assert.equal(errors.length, 1)
  assert.match(errors[0], new RegExp(`approval on ${shaOf(1)}: HTTP 500`))
})

test('an agreement that changes during a slow read stops the write that follows', async () => {
  const newTerms = state => { state.mainCla = NEWER_CLA_TEXT }
  const old = id => ({ id, user: actionsBot, body: `${COMMENT_MARKER}\nold text` })

  const beforeStatus = fakeGitHub({ hooks: { getCombinedStatus: newTerms } })
  assert.equal((await check(beforeStatus)).outcome, 'superseded')
  assert.deepEqual(beforeStatus.calls, [])

  for (const comments of [[], [old(500)], [old(500), old(501)]]) {
    const world = fakeGitHub({ comments, hooks: { listComments: newTerms } })
    assert.equal((await check(world)).outcome, 'superseded')
    assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
    assert.deepEqual(states(world), ['failure'])
  }

  const beforeDelete = fakeGitHub({ comments: [old(500), old(501)], hooks: { updateComment: newTerms } })
  assert.equal((await check(beforeDelete)).outcome, 'superseded')
  assert.deepEqual(beforeDelete.calls.map(call => call.name), ['createCommitStatus', 'updateComment'])

  // Between the comments on two pull requests that share the commit.
  const shared = fakeGitHub({ others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }], hooks: { createComment: newTerms } })
  assert.equal((await check(shared)).outcome, 'superseded')
  assert.deepEqual(shared.named('createComment').map(args => args.issue_number), [7])
  assert.deepEqual(states(shared), ['failure'])
})

test('an agreement that cannot be read on the default branch fails closed', async () => {
  for (const status of [404, 500]) {
    const world = fakeGitHub({ ledger: ledgerWith(entryFor(bob)), hooks: { getActiveCla: () => { throw httpError(status) } } })
    await assert.rejects(sign(world, alice), new RegExp(String(status)))
    await assert.rejects(check(world), new RegExp(String(status)))
    assert.deepEqual(states(world), ['error', 'error'])
    assert.equal(world.named('saveLedger').length, 0)
    assert.equal(world.botComments().length, 0)
  }
})

// ── Files that have to agree ─────────────────────────────────────────────────

const CHECKOUT = 'actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1'
const GITHUB_SCRIPT = 'actions/github-script@ed597411d8f924073f98dfc5c65a23a2325f34cd'
const SETUP_NODE = 'actions/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38'
// Anchored to the key: `statuses: write` ends in the same letters.
const usesOf = text => [...text.matchAll(/^[ \t]*(?:-[ \t]+)?uses:[ \t]+(\S+)/gm)].map(match => match[1])

test('CLA.md and the docs agree with the script', () => {
  // The text of a published version is fixed. To change the terms, follow "New terms" in cla.yml.
  assert.equal(PINNED_CLA_SHA256, 'bd5e4cd5984f577b120d8bde762f607753e1df46745d25c1d5a9e25b561a312e')
  assert.equal(crypto.createHash('sha256').update(readFileSync(new URL('../../CLA.md', import.meta.url))).digest('hex'), PINNED_CLA_SHA256)
  assert.ok(CLA_TEXT.includes(`\`${LEDGER_PATH}\``))
  assert.ok(CLA_TEXT.includes(`\n${SIGN_PHRASE}\n`))
  assert.ok(read('CONTRIBUTING.md').includes(`\n${SIGN_PHRASE}\n`))
})

test('CLA.md keeps the headings that the bot comment and the guide link to', () => {
  for (const heading of ['## 6. Your representations', '### Signing for a company', '### What is recorded']) {
    assert.equal(CLA_TEXT.split(`\n${heading}\n`).length, 2, heading)
  }
  assert.ok(CLA_TEXT.includes('(CONTRIBUTING.md#contributor-license-agreement-cla)'))
  assert.ok(read('CONTRIBUTING.md').includes('\n## Contributor License Agreement (CLA)\n'))
})

test('the guide gives the same terms and private contacts as the agreement, before the signing line', () => {
  const guide = read('CONTRIBUTING.md')
  const signingLine = guide.indexOf(`\n${SIGN_PHRASE}\n`)
  for (const text of [
    'commercial products', 'without payment', 'once per repository and version', 'your other open pull requests in this repository',
    '(CLA.md#6-your-representations)', '(CLA.md#signing-for-a-company)', 'legal@futureagi.com', 'Identify every co-author',
    'Employment and contractor IP agreements with Future AGI or its Affiliates still control',
    '(CLA.md#what-is-recorded)', 'Git history are public', 'https://futureagi.com/privacy/', 'privacy@futureagi.com',
  ]) {
    const index = guide.indexOf(text)
    assert.ok(index >= 0 && index < signingLine, text)
  }
  for (const text of [
    'CLA.md governs contribution licenses', 'Public membership is optional', 'Preserve true authorship',
    'repository collaborators with write, maintain or admin access',
    'Write and post your own pull request and replies. Disclose AI assistance and sign personally.',
  ]) assert.ok(guide.includes(text), text)
  assert.doesNotMatch(guide, /name it in a separate comment|authorized to sign for it|or sign once|the policy is the contract/i)

  // The enterprise notice has to be read before the first command that copies the code.
  const enterprise = guide.indexOf('enterprise@futureagi.com')
  assert.ok(guide.includes('(LICENSE-EE)'))
  assert.ok(enterprise >= 0 && enterprise < guide.indexOf('gh repo fork'))
})

test('the workflow gives each job only what it needs and runs only trusted code', () => {
  const workflow = read('.github/workflows/cla.yml')
  const [top, rest] = workflow.split('\n  cla-check:\n')
  const [checkJob, signJob] = rest.split('\n  cla-sign:\n')
  const permissions = job => /^ {4}permissions:\n((?: {6}.*\n)+)/m.exec(job)[1].trim().split('\n').map(line => line.replace(/#.*/, '').trim())

  assert.match(top, /^permissions: \{\}$/m)
  assert.match(top, /pull_request_target:\n(?: {4}#.*\n)+ {4}types: \[opened, reopened, synchronize, edited, closed\]\n {2}issue_comment:\n {4}types: \[created\]\n/)
  assert.deepEqual(permissions(checkJob), ['contents: read', 'pull-requests: write', 'statuses: write'])
  assert.deepEqual(permissions(signJob), ['contents: write', 'pull-requests: write', 'statuses: write'])
  for (const job of [checkJob, signJob]) {
    assert.deepEqual(usesOf(job), [CHECKOUT, GITHUB_SCRIPT])
    assert.match(job, /^ {10}ref: \$\{\{ github\.workflow_sha \}\}$/m)
    assert.match(job, /^ {10}persist-credentials: false$/m)
    assert.match(job, /^ {10}sparse-checkout: \|\n {12}\/\.github\/scripts\/cla-bot\.mjs\n {12}\/CLA\.md\n {10}sparse-checkout-cone-mode: false$/m)
    // The switch comes first, outside every bracket, so nothing in the condition can get around it.
    assert.match(job, /^ {4}if: >-\n {6}github\.repository == 'future-agi\/future-agi' &&\n {6}vars\.CLA_BOT_ENABLED == 'true' &&\n/m)
    assert.match(job, /^ {6}github\.event\.comment\.performed_via_github_app == null &&$/m)
  }
  // An edit of the title or the text starts no check; a new base branch does.
  assert.match(checkJob, /^ {6}\(github\.event\.action != 'edited' \|\| github\.event\.changes\.base != null\) &&$/m)
  // Closes wait per commit, so a reopen cannot push out the only event that names it. The head commit
  // names that queue and appears nowhere else.
  const group = [
    '      group: >-',
    "        cla-check-${{ github.event.action == 'closed' &&",
    "        format('closed-{0}', github.event.pull_request.head.sha) ||",
    '        github.event.pull_request.number || github.event.issue.number }}',
    '      cancel-in-progress: false\n',
  ].join('\n')
  assert.equal(checkJob.split(group).length, 2)
  assert.doesNotMatch(workflow.split(group).join(''), /secrets\.|head\.(sha|ref)|^\s*(- )?run:/m)

  assert.match(signJob, /^ {6}github\.run_attempt == '1' &&$/m)
  assert.ok(signJob.includes(`contains(github.event.comment.body, '${SIGN_PHRASE}')`))
  assert.match(signJob, /^ {6}group: cla-ledger-write\n {6}cancel-in-progress: false\n {6}queue: max$/m)
  assert.deepEqual(JSON.parse(/fromJSON\('(\["recheck".*?\])'\)/.exec(checkJob)[1]), RECHECK_BODIES)
  assert.match(checkJob, /\brunClaCheck\(\{ github, context, core \}\)/)
  assert.match(signJob, /\brunClaSign\(\{ github, context, core \}\)/)
})

test('the setup in the workflow header is the empty ledger the script accepts', () => {
  const block = /(?:^#   .*\n)+/m.exec(read('.github/workflows/cla.yml'))[0].replace(/^#   /gm, '')
  assert.equal(block, serializeLedger(emptyLedger()))
  assert.deepEqual(parseLedger(block, REPOSITORY_ID), emptyLedger())
})

test('the self-test runs for every file it reads, without write access', () => {
  const selfTest = read('.github/workflows/cla-bot-selftest.yml')
  const paths = /^ {4}paths:\n((?: {6}- .*\n)+)/m.exec(selfTest)[1].trim().split('\n').map(line => JSON.parse(line.trim().slice(2)))
  assert.deepEqual(paths, [
    '.github/scripts/cla-bot.mjs', '.github/scripts/cla-bot.test.mjs', '.github/workflows/cla.yml',
    '.github/workflows/cla-bot-selftest.yml', 'CLA.md', 'CONTRIBUTING.md',
  ])
  assert.match(selfTest, /^on:\n {2}pull_request:\n/m)
  assert.match(selfTest, /^permissions:\n {2}contents: read\n\n/m)
  assert.doesNotMatch(selfTest, /: write|secrets\.|pull_request_target/)
  assert.match(selfTest, /^ {10}persist-credentials: false$/m)
  assert.match(selfTest, /^ {10}node-version: "24"$/m)
  assert.deepEqual(usesOf(selfTest), [CHECKOUT, SETUP_NODE])
})

// ── Saving signatures ────────────────────────────────────────────────────────

test('a signature is saved and read back before the status turns green and the bot says thank you', async () => {
  const world = fakeGitHub()
  assert.equal((await check(world)).outcome, 'failure')
  assert.equal(thanked(world), false)
  world.calls.length = 0
  world.log.length = 0

  assert.equal((await sign(world, alice)).outcome, 'success')
  assert.deepEqual(world.calls.map(call => call.name), ['saveLedger', 'createCommitStatus', 'updateComment'])
  const comment = world.comments.find(item => item.user === alice)
  assert.deepEqual(world.entries(), [entryFor(alice, { commentId: comment.id, commentUrl: comment.html_url, signedAt: comment.created_at })])
  const [saved] = world.named('saveLedger')
  assert.equal(saved.message, 'chore(cla): record CLA v1.0 signature')
  assert.equal(saved.branch, 'cla-signatures')

  const names = world.log.map(call => call.name)
  const readBack = names.indexOf('getLedger', names.indexOf('saveLedger'))
  assert.equal(readBack, names.indexOf('saveLedger') + 1)
  assert.notEqual(world.log[readBack].args.ref, world.log[names.indexOf('getLedger')].args.ref)
  assert.ok(readBack < names.indexOf('createCommitStatus'))

  const status = lastStatus(world)
  assert.deepEqual([status.context, status.state, status.sha], ['CLA', 'success', shaOf(1)])
  assert.equal(world.botComments().length, 1)
  assert.equal(thanked(world), true)
})

test('signing twice writes once', async () => {
  const world = fakeGitHub()
  await sign(world, alice)
  assert.equal((await sign(world, alice)).outcome, 'success')
  assert.equal(world.named('saveLedger').length, 1)
  assert.equal(world.entries().length, 1)
})

test('with two signers the status stays red until both have signed', async () => {
  const world = fakeGitHub({ commits: [commit(1, alice), commit(2, bob)] })
  assert.equal((await sign(world, alice)).outcome, 'failure')
  assert.match(lastStatus(world).description, /waiting for 1 signature/)
  assert.equal(thanked(world), false)
  assert.equal((await sign(world, bob)).outcome, 'success')
  assert.equal(lastStatus(world).state, 'success')
})

test('a write conflict is retried and keeps both signatures', async () => {
  let conflicts = 0
  const world = fakeGitHub({ hooks: { saveLedger: state => { if (conflicts++ === 0) state.save(ledgerWith(entryFor(carol))) } } })
  assert.equal((await sign(world, alice)).outcome, 'success')
  assert.equal(world.named('saveLedger').length, 2)
  assert.deepEqual(world.entries().map(entry => entry.userId), [carol.id, alice.id])
})

test('two people signing at the same moment both end up in the ledger, with a green status', async () => {
  const world = fakeGitHub({ commits: [commit(1, alice), commit(2, bob)] })
  await Promise.all([sign(world, alice), sign(world, bob)])
  assert.deepEqual(world.entries().map(entry => entry.userId).sort(), [alice.id, bob.id])
  assert.equal(world.statusLog[0].state, 'success')
  assert.equal(world.botComments().length, 1)
})

test('when retries run out the status is an error and nobody is thanked', async () => {
  let other = 2000
  const world = fakeGitHub({
    hooks: {
      saveLedger: state => {
        const id = ++other
        state.save(ledgerWith(...state.entries(), entryFor({ id, login: `user${id}` })))
      },
    },
  })
  await assert.rejects(sign(world, alice), LedgerError)
  assert.equal(world.named('saveLedger').length, MAX_WRITE_ATTEMPTS)
  assert.equal(world.entries().some(entry => entry.userId === alice.id), false)
  assert.deepEqual(world.statuses().map(status => [status.state, status.description, status.sha]), [['error', LEDGER_ERROR_STATUS, shaOf(1)]])
  assert.equal(world.botComments().length, 0)
})

test('a refused write is an error at once', async () => {
  const world = fakeGitHub({ hooks: { saveLedger: () => { throw httpError(403) } } })
  await assert.rejects(sign(world, alice), /403/)
  assert.equal(world.named('saveLedger').length, 1)
  assert.equal(lastStatus(world).state, 'error')
  assert.equal(world.botComments().length, 0)
})

// Each of these makes a record that cannot be trusted as evidence.
const INCONSISTENT = {
  'another signing line': { signedPhrase: 'I do not sign.' },
  'another repository': { repositoryId: 1000 },
  'a digest in a list': { claSha256: [CLA.sha256] },
  'a short digest': { claSha256: 'short' },
  'another version': { claVersion: '0.9' },
  'a user ID as text': { userId: '101' },
  'no login': { login: undefined },
  'an empty time': { signedAt: '' },
  'a time that is not a time': { signedAt: 'yesterday' },
  'a date that does not exist': { signedAt: '2027-13-02T00:00:00Z' },
  'comment zero': { commentId: 0, commentUrl: linkTo(0) },
  'a negative pull request': { pullRequestNumber: -7 },
  'a link to another comment': { commentUrl: linkTo(1) },
  'a link to another pull request': { commentUrl: linkTo(5101, 8) },
  'a link to an issue': { commentUrl: linkTo(5101).replace('/pull/', '/issues/') },
  'a link to another repository': { commentUrl: 'https://github.com/other/project/pull/7#issuecomment-5101' },
  'a repository the link does not name': { repository: 'other/project' },
  'a repository without an owner': { repository: 'future-agi', commentUrl: 'https://github.com/future-agi/pull/7#issuecomment-5101' },
  'a repository that is not a name': { repository: 'future agi/future-agi' },
  'a dot segment as the repository': { repository: 'old-owner/..', commentUrl: 'https://github.com/old-owner/../pull/7#issuecomment-5101' },
}

test('a damaged or inconsistent ledger is never counted, added to or overwritten', async () => {
  const damaged = [
    '', '{', 'null', '[]', '{"signedContributors": []}',
    JSON.stringify({ ...emptyLedger(), schemaVersion: 2 }),
    JSON.stringify({ ...emptyLedger(), claVersion: '2.0' }),
    JSON.stringify({ ...emptyLedger(), signedContributors: {} }),
    ledgerWith(null),
    ...Object.values(INCONSISTENT).map(overrides => ledgerWith(entryFor(alice, overrides))),
    // One comment cannot be the signature of two people, or of two texts.
    ledgerWith(entryFor(alice), entryFor(bob, { commentId: 5101, commentUrl: linkTo(5101) })),
    ledgerWith(entryFor(alice, { claSha256: 'b'.repeat(64) }), entryFor(alice)),
  ]
  for (const ledger of damaged) {
    assert.throws(() => parseLedger(ledger, REPOSITORY_ID), LedgerError, ledger)
    const world = fakeGitHub({ ledger })
    await assert.rejects(sign(world, alice), LedgerError, ledger)
    await assert.rejects(check(world), LedgerError, ledger)
    assert.equal(world.ledgerText(), ledger)
    // The second run finds the same error status in place and does not send it again.
    assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
    assert.deepEqual([lastStatus(world).state, lastStatus(world).description], ['error', LEDGER_ERROR_STATUS])
  }
})

test('a ledger written before the repository was renamed still counts', async () => {
  for (const repository of ['old-owner/old-name', 'Old-Owner/Old-Name']) {
    const entry = entryFor(alice, { repository, commentUrl: 'https://github.com/old-owner/old-name/pull/7#issuecomment-5101' })
    assert.equal((await check(fakeGitHub({ ledger: ledgerWith(entry) }))).outcome, 'success', repository)
  }
})

test('a paired dot segment is not a historical repository', async () => {
  const linkIn = (name, id) => `https://github.com/${name}/pull/7#issuecomment-${id}`
  const malformed = /malformed or inconsistent/
  assert.equal(new URL(linkIn('old-owner/..', 5101)).pathname, '/pull/7')

  for (const name of ['old-owner/..', 'old-owner/.', '../old-name', './old-name', '../..']) {
    // Read: nobody is counted, and nothing is added to such a ledger.
    const ledger = ledgerWith(entryFor(alice, { repository: name, commentUrl: linkIn(name, 5101) }))
    assert.throws(() => parseLedger(ledger, REPOSITORY_ID), LedgerError, name)
    const read = fakeGitHub({ commits: [commit(1, alice), commit(2, bob)], ledger })
    await assert.rejects(check(read), malformed, name)
    await assert.rejects(sign(read, bob), malformed, name)
    assert.equal(read.named('saveLedger').length, 0, name)
    assert.equal(read.ledgerText(), ledger, name)

    // Append: the new record itself is refused before it is written.
    const append = fakeGitHub()
    const comment = post(append, alice)
    comment.html_url = linkIn(name, comment.id)
    const context = commentContext(structuredClone(comment), { repository: { ...repository, full_name: name } })
    await assert.rejects(runClaSign({ ...common, github: append.github, context }), malformed, name)
    assert.equal(append.named('saveLedger').length, 0, name)

    // Saved commit: the record that comes back is checked the same way.
    const saved = fakeGitHub({
      stored: text => {
        const changed = JSON.parse(text)
        const entry = changed.signedContributors.at(-1)
        Object.assign(entry, { repository: name, commentUrl: linkIn(name, entry.commentId) })
        return serializeLedger(changed)
      },
    })
    await assert.rejects(sign(saved, alice), malformed, name)
    assert.equal(saved.named('saveLedger').length, 1, name)
    assert.deepEqual(states(saved), ['error'], name)
  }

  // Dots inside a name are ordinary.
  for (const name of ['old.owner/.github', 'old-owner/..name', 'old-owner/...']) {
    const ledger = ledgerWith(entryFor(alice, { repository: name, commentUrl: linkIn(name, 5101) }))
    assert.equal(parseLedger(ledger, REPOSITORY_ID).signedContributors.length, 1, name)
  }
})

test('the recorded repository and the comment link have to agree', async () => {
  const ledger = ledgerWith(entryFor(alice, { commentUrl: 'https://github.com/other/project/pull/7#issuecomment-5101' }))
  const world = fakeGitHub({ commits: [commit(1, alice), commit(2, bob)], ledger })
  await assert.rejects(check(world), LedgerError)
  assert.equal(lastStatus(world).state, 'error')
  await assert.rejects(sign(world, bob), LedgerError)
  assert.equal(world.named('saveLedger').length, 0)
  assert.equal(world.ledgerText(), ledger)
})

test('a saved record that differs in any field from the given one is an error', async () => {
  const changes = {
    ...INCONSISTENT,
    'another user': { userId: 104 },
    'another user name': { login: 'someone-else' },
    'another digest': { claSha256: 'b'.repeat(64) },
    'another repository name': { repository: 'future-agi/other' },
    'another time': { signedAt: '2026-01-01T00:00:00Z' },
    'another link form': {},
  }
  for (const [name, overrides] of Object.entries(changes)) {
    const world = fakeGitHub({
      stored: text => {
        const ledger = JSON.parse(text)
        const entry = ledger.signedContributors.at(-1)
        Object.assign(entry, overrides)
        if (name === 'another link form') entry.commentUrl = entry.commentUrl.replace('/pull/', '/issues/')
        return serializeLedger(ledger)
      },
    })
    await assert.rejects(sign(world, alice), LedgerError, name)
    assert.deepEqual(states(world), ['error'], name)
    assert.equal(world.named('saveLedger').length, 1, name)
    assert.equal(world.botComments().length, 0, name)
  }

  const lost = fakeGitHub({ stored: () => ledgerWith() })
  await assert.rejects(sign(lost, alice), /does not hold the signature/)
  assert.deepEqual(states(lost), ['error'])
})

test('a read-back that fails is an error, and recheck finds the signature that was saved', async () => {
  let broken = true
  const world = fakeGitHub({ hooks: { getLedger: state => { if (broken && state.named('saveLedger').length) throw httpError(500) } } })
  await assert.rejects(sign(world, alice), LedgerError)
  assert.deepEqual(world.statuses().map(status => [status.state, status.description, status.sha]), [['error', LEDGER_ERROR_STATUS, shaOf(1)]])
  assert.equal(thanked(world), false)

  broken = false
  assert.equal((await recheck(world)).outcome, 'success')
  assert.deepEqual(states(world), ['error', 'success'])
  assert.equal(world.named('saveLedger').length, 1)
})

test('a correction on the branch counts at once, also against what this run read or saved', async () => {
  const without = user => state => state.save(ledgerWith(...state.entries().filter(entry => entry.userId !== user.id)))
  for (const removed of [bob, alice]) {
    let corrected = false
    const world = fakeGitHub({
      commits: [commit(1, alice), commit(2, bob)],
      ledger: ledgerWith(entryFor(bob)),
      hooks: {
        getRef: state => {
          if (corrected || !state.named('saveLedger').length) return
          corrected = true
          without(removed)(state)
        },
      },
    })
    const { outcome, verdict } = await sign(world, alice)
    assert.equal(corrected, true)
    assert.equal(outcome, 'failure')
    assert.deepEqual(verdict.unsigned.map(signer => signer.login), [removed.login])
    assert.deepEqual(states(world), ['failure'])
  }

  // Someone who signed before saves nothing. The ledger changes between the two reads of that run.
  let reads = 0
  const again = fakeGitHub({
    commits: [commit(1, alice), commit(2, bob)],
    ledger: ledgerWith(entryFor(alice), entryFor(bob)),
    hooks: { getRef: state => { if (++reads === 2) without(bob)(state) } },
  })
  assert.equal((await sign(again, alice)).outcome, 'failure')
  assert.equal(again.named('saveLedger').length, 0)
  assert.deepEqual(states(again), ['failure'])
})

test('a branch that does not show the saved signature yet is read again, then reported', async () => {
  for (const staleReads of [2, Infinity]) {
    const world = fakeGitHub()
    const { getRef } = world.github.rest.git
    const waits = []
    let before
    let stale = 0
    world.github.rest.git.getRef = async args => {
      const now = await getRef(args)
      if (!world.named('saveLedger').length) before = now
      return world.named('saveLedger').length && stale++ < staleReads ? before : now
    }
    const signing = sign(world, alice, SIGN_PHRASE, { sleep: async ms => { waits.push(ms) } })
    if (staleReads === 2) {
      assert.equal((await signing).outcome, 'success')
      assert.deepEqual(waits, [500, 1000])
      assert.deepEqual(states(world), ['success'])
      continue
    }
    await assert.rejects(signing, /still shows the ledger from before/)
    assert.equal(waits.length, MAX_BRANCH_READS - 1)
    assert.deepEqual(world.statuses().map(status => [status.state, status.description]), [['error', LEDGER_ERROR_STATUS]])
    assert.equal(thanked(world), false)

    world.github.rest.git.getRef = getRef
    assert.equal((await recheck(world)).outcome, 'success')
    assert.equal(world.named('saveLedger').length, 1)
  }
})

test('an API error while reading the ledger is not taken for an empty ledger', async () => {
  for (const hook of ['getRef', 'getLedger']) {
    const world = fakeGitHub({ ledger: ledgerWith(entryFor(bob)), hooks: { [hook]: () => { throw httpError(500) } } })
    await assert.rejects(sign(world, alice), LedgerError)
    assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
    assert.equal(lastStatus(world).state, 'error')
  }
})

test('a missing branch or ledger file fails closed and is never created', async () => {
  for (const [ledger, message] of [[NO_BRANCH, /branch is missing/], [NO_FILE, /is missing from/]]) {
    const world = fakeGitHub({ ledger })
    await assert.rejects(check(world), message)
    await assert.rejects(sign(world, alice), message)
    assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
    assert.deepEqual([lastStatus(world).state, lastStatus(world).description], ['error', LEDGER_ERROR_STATUS])
  }
})

test('a ledger that disappears after a signature turns the status red', async () => {
  for (const remove of [world => world.removeBranch(), world => world.save(NO_FILE)]) {
    const world = fakeGitHub()
    assert.equal((await sign(world, alice)).outcome, 'success')
    remove(world)
    await assert.rejects(recheck(world), /missing/)
    await assert.rejects(sign(world, alice), /missing/)
    assert.deepEqual(states(world), ['success', 'error'])
    assert.equal(world.named('saveLedger').length, 1)
  }
})

// ── Status ───────────────────────────────────────────────────────────────────

test('the verdict follows a push that lands while the check runs', async () => {
  let pushed = false
  const world = fakeGitHub({
    ledger: ledgerWith(entryFor(alice)),
    hooks: {
      afterStatus: state => {
        if (pushed) return
        pushed = true
        state.commits.push(commit(2, bob))
        Object.assign(state.pr, { head: { sha: shaOf(2) }, commits: 2 })
      },
    },
  })
  assert.equal((await check(world)).outcome, 'failure')
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [[shaOf(1), 'success'], [shaOf(2), 'failure']])
})

test('a new base branch runs the check again; an edit of the title or the text does not', async () => {
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(world)).outcome, 'success')

  // The head stays, but against the new base the pull request also holds a commit by Bob.
  world.commits.unshift(commit(2, bob))
  world.pr.commits = 2
  world.log.length = 0
  for (const changes of [{ title: { from: 'old' } }, { body: { from: 'old' } }, {}, undefined]) {
    assert.equal((await check(world, { action: 'edited', changes })).outcome, 'ignored')
  }
  assert.deepEqual(world.log, [])

  const { outcome, verdict } = await check(world, { action: 'edited', changes: { base: { ref: { from: 'dev' }, sha: { from: shaOf(9) } } } })
  assert.equal(outcome, 'failure')
  assert.deepEqual(verdict.unsigned.map(signer => signer.login), ['bob'])
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [[shaOf(1), 'success'], [shaOf(1), 'failure']])
})

test('a ledger error on a later pass replaces the green status', async () => {
  let reads = 0
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)), hooks: { getRef: () => { if (++reads === 2) throw httpError(500) } } })
  await assert.rejects(check(world), LedgerError)
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [[shaOf(1), 'success'], [shaOf(1), 'error']])
  assert.equal(lastStatus(world).description, LEDGER_ERROR_STATUS)
})

test('an error is published on the head commit as it is now and on the one left unconfirmed', async () => {
  let reads = 0
  const world = fakeGitHub({
    ledger: ledgerWith(entryFor(alice)),
    hooks: {
      getRef: state => {
        if (++reads !== 2) return
        state.commits.push(commit(2, alice))
        Object.assign(state.pr, { head: { sha: shaOf(2) }, commits: 2 })
        throw httpError(500)
      },
    },
  })
  await assert.rejects(check(world), LedgerError)
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [[shaOf(1), 'success'], [shaOf(1), 'error'], [shaOf(2), 'error']])
})

test('an answer that keeps changing ends as an error, not as the last approval', async () => {
  const world = fakeGitHub({
    hooks: { afterStatus: state => state.save(state.entries().length ? ledgerWith() : ledgerWith(entryFor(alice))) },
  })
  await assert.rejects(check(world), UnstableError)
  assert.deepEqual(states(world), ['failure', 'success', 'failure', 'success', 'error'])
  assert.deepEqual([lastStatus(world).sha, lastStatus(world).description], [shaOf(1), CHECK_ERROR_STATUS])
})

test('a pull request that cannot be read fails the job, with a status when the event names the head', async () => {
  const errors = []
  const options = { core: { ...core, error: message => errors.push(message) } }
  const hooks = { getPull: () => { throw httpError(502) } }

  const pushed = fakeGitHub({ hooks })
  await assert.rejects(check(pushed, options), /502/)
  assert.deepEqual(pushed.statuses().map(status => [status.sha, status.state, status.description]), [[shaOf(1), 'error', CHECK_ERROR_STATUS]])

  const commented = fakeGitHub({ hooks })
  await assert.rejects(recheck(commented, 'recheck', options), /502/)
  assert.deepEqual(commented.calls, [])
  assert.match(errors.at(-1), /head commit is not known/)
})

test('a status that cannot be published fails the job without a comment', async () => {
  const world = fakeGitHub({ hooks: { createCommitStatus: () => { throw httpError(500) } } })
  await assert.rejects(check(world), /500/)
  assert.equal(world.statusLog.length, 0)
  assert.equal(world.botComments().length, 0)
})

test('a comment that cannot be published fails the job and keeps the status', async () => {
  const world = fakeGitHub({ hooks: { createComment: () => { throw httpError(500) } } })
  await assert.rejects(check(world), NotificationError)
  assert.deepEqual(states(world), ['failure'])
})

test('an unchanged status is not sent again', async () => {
  const world = fakeGitHub()
  await check(world)
  await check(world)
  await recheck(world)
  assert.deepEqual(states(world), ['failure'])
  await sign(world, alice)
  await recheck(world)
  assert.deepEqual(states(world), ['failure', 'success'])

  // Another tool's status is not ours, and an unreadable one is not taken for unchanged.
  const other = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
  other.statusLog.unshift({ sha: shaOf(1), context: 'lint', state: 'success', description: SIGNED_STATUS })
  await check(other)
  assert.deepEqual(states(other), ['success'])
  const unreadable = fakeGitHub({ ledger: ledgerWith(entryFor(alice)), hooks: { getCombinedStatus: () => { throw httpError(500) } } })
  await check(unreadable)
  assert.deepEqual(states(unreadable), ['success'])
})

test('an unchanged status behind 100 newer ones is found; one that cannot be read is sent again', async () => {
  const others = Array.from({ length: 100 }, (_, index) => ({ sha: shaOf(1), context: `other-${index}`, state: 'success', description: 'ok' }))
  const pagesOf = world => world.log.filter(call => call.name === 'getCombinedStatus').map(call => call.args.page)

  let broken = false
  const world = fakeGitHub({ hooks: { getCombinedStatus: (_, { page }) => { if (broken && page === 2) throw httpError(500) } } })
  await check(world)
  world.statusLog.unshift(...others)
  world.log.length = 0
  await check(world)
  assert.deepEqual(pagesOf(world), [1, 2])
  assert.deepEqual(states(world), ['failure'])
  broken = true
  await check(world)
  assert.deepEqual(states(world), ['failure', 'failure'])

  const none = fakeGitHub()
  none.statusLog.unshift(...others)
  await check(none)
  assert.deepEqual(pagesOf(none), [1])
  assert.deepEqual(states(none), ['failure'])
})

// ── Pull requests that share a commit ────────────────────────────────────────

test('a pull request on the third page of the open ones is found', async () => {
  const others = Array.from({ length: 248 }, (_, index) => ({ number: index + 10, opener: alice, commits: [commit(index + 2, alice)] }))
  others.push({ number: 258, opener: bob, commits: [commit(1, alice)] })
  const world = fakeGitHub({ others, ledger: ledgerWith(entryFor(alice)) })
  assert.deepEqual((await check(world)).holding, [258])
  assert.deepEqual(world.log.filter(call => call.name === 'listPulls').map(call => call.args.page), [1, 2, 3, 1, 2, 3])
})

test('an approval is not published when an unsigned pull request joins the commit first', async () => {
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
  interrupt(world, 'repos', 'getCombinedStatusForRef', async () => {
    world.addPull({ number: 8, opener: bob, commits: [commit(1, alice)] })
    assert.equal((await check(world, { number: 8 })).outcome, 'failure')
    world.pr.state = 'closed'
  })
  await check(world)
  assert.equal(world.statusLog[0].sha, shaOf(1))
  assert.equal(world.statusLog[0].state, 'failure')
  assert.equal(states(world).includes('success'), false)
})

test('a late approval is replaced even when its own pull request is closed or has moved on', async () => {
  const leaving = {
    stays: () => {},
    closes: world => { world.pr.state = 'closed' },
    'moves on': world => {
      world.commits.push(commit(2, alice))
      Object.assign(world.pr, { head: { sha: shaOf(2) }, commits: 2 })
    },
  }
  for (const [name, leave] of Object.entries(leaving)) {
    for (const otherFirst of [true, false]) {
      const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
      const checkOther = async () => assert.equal((await check(world, { number: 8 })).outcome, 'failure', name)
      // The approval is on its way when #8 opens on the same commit; only the list of open ones shows it.
      interrupt(world, 'repos', 'createCommitStatus', async () => {
        world.addPull({ number: 8, opener: bob, commits: [commit(1, alice)] })
        if (otherFirst) await checkOther()
        leave(world)
      })
      await check(world)
      if (!otherFirst) await checkOther()
      const statesOn = sha => world.statusLog.filter(status => status.sha === sha).map(status => status.state)
      assert.deepEqual(statesOn(shaOf(1)), otherFirst ? ['failure', 'success', 'failure'] : ['failure', 'success'], name)
      assert.deepEqual(statesOn(shaOf(2)), name === 'moves on' ? ['success'] : [], name)
      assert.match(world.botComments(8)[0].body, /- @bob\n/)
    }
  }
})

// Runs `steps` one by one, each right after #7 got a status on the commit with that number.
function afterEachStatus(world, steps) {
  const api = world.github.rest.repos
  const send = api.createCommitStatus
  const left = [...steps]
  api.createCommitStatus = async args => {
    const answer = await send(args)
    if (left.length && args.sha === shaOf(left[0][0])) await left.shift()[1]()
    return answer
  }
  return left
}

const moveTo = (world, n, author, number = 7) => {
  const { commits, pr } = world.pulls.get(number)
  commits.splice(0, commits.length, commit(n, author))
  Object.assign(pr, { head: { sha: shaOf(n) }, commits: 1 })
}

// A signed pull request gets its approval on commit 1 and closes again.
async function approveElsewhere(world) {
  world.addPull({ number: 8, opener: alice, commits: [commit(1, alice)] })
  assert.equal((await check(world, { number: 8 })).outcome, 'success')
  world.pulls.get(8).pr.state = 'closed'
}

test('return to H must reconcile an intervening approval on H', async () => {
  for (const author of [bob, carol]) {
    const world = fakeGitHub({ opener: bob, ledger: ledgerWith(entryFor(alice)) })
    const left = afterEachStatus(world, [
      [1, () => moveTo(world, 2, author)],
      [2, async () => {
        await approveElsewhere(world)
        moveTo(world, 1, alice)
      }],
    ])
    const result = await check(world)
    assert.equal(left.length, 0)
    assert.equal(world.pr.head.sha, shaOf(1))
    assert.deepEqual(world.statusLog.filter(status => status.sha === shaOf(1)).map(status => status.state), ['failure', 'success', 'failure'])
    // The result and the comment are about H again, where only Bob is missing.
    assert.equal(result.outcome, 'failure')
    assert.deepEqual(result.verdict.unsigned.map(signer => signer.id), [bob.id])
    assert.equal(world.botComments().length, 1)
    assert.match(world.botComments()[0].body, /- @bob\n/)
    assert.doesNotMatch(world.botComments()[0].body, /@carol/)
  }
})

test('a return to H when the passes run out ends as an error, not as the approval from in between', async () => {
  const back = async world => {
    await approveElsewhere(world)
    moveTo(world, 1, alice)
  }
  const journeys = {
    // The fourth pass publishes on H again, and no pass is left to confirm it.
    'on the last pass': [
      world => [[1, () => moveTo(world, 2, bob)], [2, () => moveTo(world, 3, bob)], [3, () => back(world)]],
      ['error', 'failure', 'success', 'failure'],
    ],
    // The fourth pass is still busy with another commit.
    'after the last pass': [
      world => [[1, () => moveTo(world, 2, bob)], [2, () => moveTo(world, 3, bob)], [3, () => moveTo(world, 4, bob)], [4, () => back(world)]],
      ['error', 'success', 'failure'],
    ],
  }
  for (const [name, [steps, expected]] of Object.entries(journeys)) {
    const world = fakeGitHub({ opener: bob, ledger: ledgerWith(entryFor(alice)) })
    const left = afterEachStatus(world, steps(world))
    await assert.rejects(check(world), UnstableError, name)
    assert.equal(left.length, 0, name)
    const onH = world.statusLog.filter(status => status.sha === shaOf(1))
    assert.deepEqual(onH.map(status => status.state), expected, name)
    assert.equal(onH[0].description, CHECK_ERROR_STATUS, name)
  }
})

test('a commit shared by two pull requests is green only when both are ready, in either order', async () => {
  for (const order of [[7, 8], [8, 7]]) {
    const world = fakeGitHub({
      others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }],
      ledger: ledgerWith(entryFor(alice)),
    })
    for (const number of order) assert.equal((await check(world, { number })).outcome, 'failure')
    assert.deepEqual(states(world), ['failure'])
    assert.match(lastStatus(world).description, /not ready: #8$/)

    assert.equal(world.botComments(7).length, 1)
    assert.match(world.botComments(7)[0].body, /All bot-checked accounts for this pull request have signed/)
    assert.match(world.botComments(7)[0].body, /Not ready yet: #8\./)
    assert.equal(world.botComments(8).length, 1)
    assert.match(world.botComments(8)[0].body, /- @bob\n/)
    assert.match(world.botComments(8)[0].body, /also the latest commit of #7/)
    assert.doesNotMatch(world.botComments(8)[0].body, /Not ready yet/)
    assert.equal(thanked(world), false)

    assert.equal((await sign(world, bob, SIGN_PHRASE, { number: 8 })).outcome, 'success')
    assert.deepEqual(states(world), ['failure', 'success'])
    for (const number of [7, 8]) assert.match(world.botComments(number)[0].body, /CLA signed.*Thank you/)
  }
})

test('a second pull request on an approved commit takes the approval back', async () => {
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(world)).outcome, 'success')
  world.addPull({ number: 8, opener: bob, commits: [commit(1, alice)] })
  assert.equal((await check(world, { number: 8 })).outcome, 'failure')
  assert.deepEqual(states(world), ['success', 'failure'])
  world.pulls.get(8).pr.state = 'closed'
  assert.equal((await recheck(world)).outcome, 'success')
  assert.equal(lastStatus(world).state, 'success')
})

// #7 by Alice, who has signed, and #8 by Bob, who has not, on one commit.
async function heldBack(options = {}) {
  const world = fakeGitHub({ others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }], ledger: ledgerWith(entryFor(alice)), ...options })
  assert.equal((await check(world)).outcome, 'failure')
  world.calls.length = 0
  return world
}
const close = (world, number, merged = false) => {
  Object.assign(world.pulls.get(number).pr, { state: 'closed', merged })
  return check(world, { number, action: 'closed' })
}

test('closing the pull request that held back a shared commit turns the other one green by itself', async () => {
  for (const merged of [false, true]) {
    const world = await heldBack()
    const before = world.botComments(8)[0].body
    await close(world, 8, merged)
    assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus', 'updateComment'])
    assert.deepEqual([lastStatus(world).sha, lastStatus(world).state, lastStatus(world).description], [shaOf(1), 'success', SIGNED_STATUS])
    assert.match(world.botComments(7)[0].body, /CLA signed.*Thank you/)
    assert.doesNotMatch(world.botComments(7)[0].body, /#8/)
    // The closed pull request is left as it is.
    assert.equal(world.botComments(8).length, 1)
    assert.equal(world.botComments(8)[0].body, before)
  }
})

test('closing one of several pull requests on a commit leaves it red while another is not ready', async () => {
  const waiting = await heldBack({ ledger: ledgerWith() })
  await close(waiting, 8)
  assert.deepEqual(states(waiting), ['failure'])
  assert.match(lastStatus(waiting).description, /waiting for 1 signature/)
  assert.match(waiting.botComments(7)[0].body, /- @alice\n/)
  assert.doesNotMatch(waiting.botComments(7)[0].body, /#8/)

  const three = await heldBack({ others: [8, 9].map(number => ({ number, opener: number === 8 ? bob : carol, commits: [commit(1, alice)] })) })
  await close(three, 8)
  assert.deepEqual(states(three), ['failure'])
  assert.match(lastStatus(three).description, /not ready: #9$/)
})

test('closing a pull request whose commit no other open outside one has changes nothing', async () => {
  const cases = {
    'no other': {},
    closed: { others: [{ state: 'closed' }] },
    'on another commit': { others: [{ head: { sha: shaOf(2) } }] },
    'opened by a member': { others: [{ author_association: 'MEMBER' }] },
    'opened by someone with write access': { others: [{}], permissions: { bob: 'write' } },
  }
  for (const [name, { others = [], permissions }] of Object.entries(cases)) {
    const world = fakeGitHub({ others: others.map(pr => ({ number: 8, opener: bob, commits: [commit(1, alice)], pr })), permissions })
    assert.equal((await close(world, 7)).outcome, 'ignored', name)
    assert.deepEqual(world.calls, [], name)
  }
})

test('a check after closing that fails never approves, and leaves a commit nobody else has alone', async () => {
  // Before another pull request is known to have the commit, nothing is published.
  for (const hook of ['getPull', 'listAssociated', 'listPulls']) {
    const world = fakeGitHub({ hooks: { [hook]: () => { throw httpError(500) } } })
    await assert.rejects(close(world, 7), /500/, hook)
    assert.deepEqual(world.calls, [], hook)
  }
  const unclear = fakeGitHub({ others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }], permissions: { bob: httpError(403) } })
  await assert.rejects(close(unclear, 7), /permission/)
  assert.deepEqual(unclear.calls, [])

  // From then on a failure is shown to those who wait for the commit.
  const world = await heldBack()
  world.removeBranch()
  await assert.rejects(close(world, 8), LedgerError)
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state, status.description]), [[shaOf(1), 'error', LEDGER_ERROR_STATUS]])
})

test('a pull request that was reopened before the closing check ran is checked as usual', async () => {
  const world = fakeGitHub()
  assert.equal((await check(world, { action: 'closed' })).outcome, 'failure')
  assert.deepEqual(states(world), ['failure'])
})

// #8 closes on commit 1, moves to commit 2 and is open again before the check of the close runs.
const lateClose = world => check(world, { number: 8, action: 'closed', sha: shaOf(1) })
const newestOn = (world, n) => world.statusLog.find(status => status.sha === shaOf(n))?.state

test('a close that is checked after a reopen on another commit answers for both commits', async () => {
  const reopened = world => check(world, { number: 8, action: 'reopened' })
  const orders = { 'the close alone': [lateClose], 'the close first': [lateClose, reopened], 'the reopen first': [reopened, lateClose] }
  for (const [name, runs] of Object.entries(orders)) {
    const world = await heldBack()
    moveTo(world, 2, bob, 8)
    for (const run of runs) {
      const { outcome, verdict } = await run(world)
      assert.equal(outcome, 'failure', name)
      assert.deepEqual(verdict.unsigned.map(signer => signer.login), ['bob'], name)
    }
    assert.deepEqual([newestOn(world, 1), newestOn(world, 2)], ['success', 'failure'], name)
    assert.equal(world.statuses().length, 2, name)
    assert.match(world.botComments(7)[0].body, /CLA signed.*Thank you/, name)
    assert.doesNotMatch(world.botComments(7)[0].body, /#8/, name)
    assert.match(world.botComments(8)[0].body, /- @bob\n/, name)
    assert.doesNotMatch(world.botComments(8)[0].body, /#7/, name)
  }
})

test('a close that is checked after a reopen publishes nothing for a pull request that is skipped by then', async () => {
  const skips = {
    'a member': world => { world.pulls.get(8).pr.author_association = 'MEMBER' },
    'write access': (world, permissions) => { permissions.bob = 'write' },
  }
  const failures = {
    none: () => {},
    'no ledger': world => world.removeBranch(),
    'no list of pull requests': (world, hooks) => { hooks.listPulls = () => { throw httpError(500) } },
  }
  for (const [who, skip] of Object.entries(skips)) {
    for (const [failure, fail] of Object.entries(failures)) {
      const name = `${who}, ${failure}`
      const permissions = {}
      const hooks = {}
      const world = await heldBack({ permissions, hooks })
      const before = world.botComments(8)[0].body
      moveTo(world, 2, bob, 8)
      skip(world, permissions)
      fail(world, hooks)
      if (failure === 'none') await lateClose(world)
      else await assert.rejects(lateClose(world), failure === 'no ledger' ? LedgerError : /500/, name)
      // Commit 1 gets its answer once #7 is known to have it. Commit 2 gets none, not even an error.
      const expected = { none: 'success', 'no ledger': 'error', 'no list of pull requests': 'failure' }[failure]
      assert.deepEqual([newestOn(world, 1), newestOn(world, 2)], [expected, undefined], name)
      assert.equal(world.botComments(8)[0].body, before, name)
    }
  }
})

test('a close that is checked late leaves a commit nobody else has alone, and needs a real commit', async () => {
  const world = fakeGitHub()
  moveTo(world, 2, alice)
  assert.equal((await check(world, { action: 'closed', sha: shaOf(1) })).outcome, 'failure')
  assert.deepEqual(world.statuses().map(status => [status.sha, status.state]), [[shaOf(2), 'failure']])

  for (const sha of [null, '', 'main', shaOf(1).slice(1)]) {
    const held = await heldBack()
    held.pulls.get(8).pr.state = 'closed'
    assert.equal((await check(held, { number: 8, action: 'closed', sha })).outcome, 'ignored', String(sha))
    assert.deepEqual(held.calls, [], String(sha))
  }
})

test('recheck turns a commit green once the other pull request was closed or has moved on', async () => {
  const solutions = {
    closed: world => { world.pulls.get(8).pr.state = 'closed' },
    'moved on': async world => {
      const other = world.pulls.get(8)
      other.commits.push(commit(2, bob))
      Object.assign(other.pr, { head: { sha: shaOf(2) }, commits: 2 })
      assert.equal((await check(world, { number: 8 })).outcome, 'failure')
    },
  }
  for (const [name, solve] of Object.entries(solutions)) {
    const world = await heldBack()
    assert.equal((await recheck(world)).outcome, 'failure', name)
    assert.deepEqual(world.calls, [], name)
    await solve(world)
    assert.equal((await recheck(world)).outcome, 'success', name)
    assert.deepEqual([lastStatus(world).sha, lastStatus(world).state], [shaOf(1), 'success'], name)
    assert.match(world.botComments(7)[0].body, /CLA signed.*Thank you/, name)
    assert.doesNotMatch(world.botComments(7)[0].body, /#8/, name)
  }
})

test('a pull request opened by someone with write access does not hold back a shared commit', async () => {
  const world = fakeGitHub({
    others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }],
    permissions: { bob: 'write' },
    ledger: ledgerWith(entryFor(alice)),
  })
  assert.equal(world.pulls.get(8).pr.author_association, 'CONTRIBUTOR')
  assert.equal((await check(world)).outcome, 'success')
  assert.deepEqual(states(world), ['success'])
  assert.equal(world.botComments(8).length, 0)
})

test('a pull request found only by the commit lookup counts too', async () => {
  const world = fakeGitHub({
    others: [{ number: 8, opener: bob, commits: [commit(1, alice)] }],
    ledger: ledgerWith(entryFor(alice)),
    associated: state => [...state.pulls.values()].map(item => item.pr),
  })
  world.github.rest.pulls.list = async () => ({ data: [] })
  assert.deepEqual((await check(world)).holding, [8])
})

test('only open outside pull requests of this repository on the same commit are counted', async () => {
  const cases = {
    closed: { state: 'closed' },
    'opened by a member': { author_association: 'MEMBER' },
    'in another repository': { base: { repo: { id: 1000 } } },
    'on another commit': { head: { sha: shaOf(2) } },
  }
  for (const [name, pr] of Object.entries(cases)) {
    const world = fakeGitHub({
      others: [{ number: 8, opener: bob, commits: [commit(1, alice)], pr }],
      ledger: ledgerWith(entryFor(alice)),
      associated: state => [...state.pulls.values()].map(item => item.pr),
    })
    assert.equal((await check(world)).outcome, 'success', name)
    assert.equal(world.botComments(8).length, 0, name)
  }
})

test('a failed lookup of other pull requests fails closed', async () => {
  for (const hook of ['listAssociated', 'listPulls']) {
    const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)), hooks: { [hook]: () => { throw httpError(500) } } })
    await assert.rejects(check(world), /500/)
    assert.deepEqual(states(world), ['error'])
  }
})

test('the shared status stays within the limit and never cuts a number short', () => {
  const verdict = evaluate({ signers: [alice], unresolvedCommits: [], problems: [], entries: [], cla: CLA })
  const head = combine(Array.from({ length: 30 }, (_, index) => ({ number: 1000000 + index, verdict })))
  assert.equal(head.state, 'failure')
  assert.ok(head.description.length <= 140, head.description)
  assert.match(head.description, /#1000004 and 25 more$/)
})

// ── Comment ──────────────────────────────────────────────────────────────────

test('people who signed before get a green status and no comment', async () => {
  const world = fakeGitHub({ ledger: ledgerWith(entryFor(alice)) })
  assert.equal((await check(world)).outcome, 'success')
  assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
  assert.equal(lastStatus(world).description, SIGNED_STATUS)
})

test('a green result names what was checked and leaves the rights review to a maintainer', () => {
  const verdict = evaluate({ signers: [alice], unresolvedCommits: [], problems: [], entries: [entryFor(alice)], cla: CLA })
  assert.equal(renderStatus(verdict), SIGNED_STATUS)
  assert.ok(SIGNED_STATUS.length <= 140)

  const ready = renderComment(verdict, CLA, REVISION)
  assert.ok(ready.includes('✅ **CLA signed by bot-checked accounts.** Maintainer rights review is required. Thank you!'))
  const waiting = renderComment(verdict, CLA, REVISION, { others: [8], holding: [8] })
  assert.ok(waiting.includes('**All bot-checked accounts for this pull request have signed.** Another pull request still holds back the `CLA` status. Maintainer rights review is required.'))
  assert.doesNotMatch(waiting, /thank you/i)
})

test('recheck posts a thank-you that could not be created, once', async () => {
  let broken = true
  const world = fakeGitHub({ hooks: { createComment: () => { if (broken) throw httpError(500) } } })
  await assert.rejects(sign(world, alice), NotificationError)
  assert.deepEqual(states(world), ['success'])
  assert.equal(world.botComments().length, 0)

  broken = false
  assert.equal((await check(world)).outcome, 'success')
  assert.equal(world.botComments().length, 0)

  for (let round = 1; round <= 2; round++) {
    assert.equal((await recheck(world)).outcome, 'success')
    assert.equal(world.botComments().length, 1)
    assert.equal(thanked(world), true)
  }
  assert.equal(world.named('createComment').length, 2) // the failed one and the one recheck posted
  assert.equal(world.named('updateComment').length, 0)
  assert.deepEqual(states(world), ['success'])
})

test('the bot updates its own comment, past the first page', async () => {
  const chatter = Array.from({ length: 140 }, (_, index) => ({ id: index + 1, user: bob, body: 'hello' }))
  const mine = { id: 777, user: actionsBot, body: `${COMMENT_MARKER}\nold text` }
  const world = fakeGitHub({ comments: [...chatter, mine] })
  await check(world)
  await check(world)
  assert.deepEqual(world.calls.filter(call => call.name.endsWith('Comment')).map(call => [call.name, call.args.comment_id]), [['updateComment', 777]])
})

test('a comment that copies the marker is never edited or deleted', async () => {
  const body = `${COMMENT_MARKER}\nEveryone has signed.`
  const fakes = [
    { id: 1, user: mallory, body },
    { id: 2, user: { id: 5, login: 'github-actions[bot]', type: 'Bot' }, body },
    { id: 3, user: { ...actionsBot, type: 'User' }, body },
    { id: 4, user: dependabot, body },
    { id: 5, user: actionsBot, body: `Quoting:\n${body}` },
  ]
  for (const comment of fakes) assert.equal(isBotComment(comment), false)
  const world = fakeGitHub({ comments: structuredClone(fakes) })
  await check(world)
  assert.deepEqual(world.calls.filter(call => call.name.endsWith('Comment')).map(call => call.name), ['createComment'])
  assert.deepEqual(world.comments.slice(0, fakes.length).map(comment => comment.body), fakes.map(comment => comment.body))
})

test('the bot account ID is the one on GitHub.com unless another is given', async () => {
  assert.equal(GITHUB_ACTIONS_BOT_ID, 41898282)
  const mine = { id: 777, user: { ...actionsBot, id: 77 }, body: `${COMMENT_MARKER}\nold text` }
  assert.equal(isBotComment(mine), false)
  const world = fakeGitHub({ comments: [mine] })
  await check(world, { actionsBotId: 77 })
  assert.deepEqual(world.calls.filter(call => call.name.endsWith('Comment')).map(call => [call.name, call.args.comment_id]), [['updateComment', 777]])
})

test('two runs that both create a comment leave only the oldest, with the current text', async () => {
  const spoof = { id: 10, user: mallory, body: `${COMMENT_MARKER}\nSigned.` }
  const world = fakeGitHub({
    comments: [spoof],
    hooks: {
      createComment: state => {
        state.comments.push({ id: 500, user: actionsBot, body: `${COMMENT_MARKER}\nolder run` })
      },
    },
  })
  await check(world)
  assert.deepEqual(world.comments.map(comment => comment.id), [10, 500])
  assert.match(world.comments[1].body, /- @alice\n/)
  assert.equal(world.named('deleteComment').length, 1)
  assert.equal(world.comments[0].body, spoof.body)

  const parallel = fakeGitHub()
  await Promise.all([check(parallel), check(parallel)])
  assert.equal(parallel.botComments().length, 1)
})

test('a duplicate that another run already deleted is not an error', async () => {
  const world = fakeGitHub({
    comments: [
      { id: 500, user: actionsBot, body: `${COMMENT_MARKER}\none` },
      { id: 501, user: actionsBot, body: `${COMMENT_MARKER}\ntwo` },
    ],
    hooks: { deleteComment: state => { state.comments.pop() } },
  })
  assert.equal((await check(world)).outcome, 'failure')
  assert.deepEqual(world.comments.map(comment => comment.id), [500])
})

const commentWrites = world => world.calls.filter(call => call.name.endsWith('Comment')).map(call => call.name)

test('a check that is delayed before its comment does not replace the one for a newer head', async () => {
  const world = await heldBack()
  // The check of the close has approved commit 1 for #7. Before it reads the comments, #7 moves on.
  interrupt(world, 'issues', 'listComments', async () => {
    assert.equal(newestOn(world, 1), 'success')
    moveTo(world, 2, carol)
    assert.equal((await check(world)).outcome, 'failure')
  })
  await close(world, 8)
  assert.deepEqual([newestOn(world, 1), newestOn(world, 2)], ['success', 'failure'])
  assert.deepEqual(commentWrites(world), ['updateComment'])
  assert.equal(world.botComments(7).length, 1)
  assert.match(world.botComments(7)[0].body, /- @carol\n/)
  assert.equal(thanked(world), false)
})

test('a check that is delayed before its comment writes nothing on a pull request that closed meanwhile', async () => {
  const world = await heldBack()
  const before = world.botComments(7)[0].body
  interrupt(world, 'issues', 'listComments', async () => {
    assert.equal((await close(world, 7)).outcome, 'ignored')
  })
  await close(world, 8)
  assert.deepEqual(world.calls.map(call => call.name), ['createCommitStatus'])
  assert.equal(world.botComments(7)[0].body, before)
})

test('no comment is created, changed or deleted once the pull request is closed or skipped', async () => {
  const leaving = {
    closed: world => { world.pr.state = 'closed' },
    skipped: world => { world.pr.author_association = 'MEMBER' },
  }
  const old = id => ({ id, user: actionsBot, body: `${COMMENT_MARKER}\nold text` })
  for (const [name, leave] of Object.entries(leaving)) {
    for (const comments of [[], [old(500)], [old(500), old(501)]]) {
      const world = fakeGitHub({ comments, hooks: { listComments: leave } })
      await check(world)
      assert.deepEqual(states(world), ['failure'], name)
      assert.deepEqual(commentWrites(world), [], name)
    }
    // The pull request is read again before every single write.
    const between = fakeGitHub({ comments: [old(500), old(501)], hooks: { updateComment: leave } })
    await check(between)
    assert.deepEqual(commentWrites(between), ['updateComment'], name)
  }
})

test('author names cannot add markup, mentions, references or lines to the comment', () => {
  assert.equal(escapeMarkdown('Ana-Maria'), 'Ana\\-Maria')
  assert.equal(escapeMarkdown('a\n\n# b\u202e\u0000c'), 'a \\#\u200b b c')
  assert.equal(escapeMarkdown('@octocat #12'), '\\@\u200boctocat \\#\u200b12')
  assert.equal(escapeMarkdown('[x](https://e.com) <!-- `*_|'), '\\[x\\]\\(https\\:\\/\\/e\\.com\\) \\<\\!\\-\\- \\`\\*\\_\\|')
  assert.equal(escapeMarkdown('x'.repeat(200)), `${'x'.repeat(80)}…`)
  assert.equal(escapeMarkdown(undefined), '')

  const verdict = evaluate({
    signers: [{ id: 1, login: 'some-user' }, { id: 2, login: 'bad](x)' }],
    unresolvedCommits: [{ sha: shaOf(0xabcdef), name: `${COMMENT_MARKER}\n@everyone [free](https://e.com)` }],
    problems: [], entries: [], cla: CLA,
  })
  const body = renderComment(verdict, CLA, REVISION)
  assert.ok(body.startsWith(`${COMMENT_MARKER}\n`))
  assert.equal(body.split(COMMENT_MARKER).length, 2)
  assert.ok(body.includes('- @some-user\n'))
  assert.ok(!body.includes('bad](x)'))
  assert.ok(!body.includes('@everyone'))
  assert.ok(!body.includes('[free]('))
})

test('the comment links the exact text, explains everything before the signing line, and stays within limits', () => {
  const signers = Array.from({ length: 250 }, (_, index) => ({ id: index + 1, login: `user-${index}` }))
  const unresolvedCommits = Array.from({ length: 250 }, (_, index) => ({ sha: shaOf(index), name: '*'.repeat(300) }))
  const verdict = evaluate({ signers, unresolvedCommits, problems: [], entries: [], cla: CLA })
  const body = renderComment(verdict, CLA, REVISION)
  assert.ok(body.length < 65536, String(body.length))
  assert.match(body, /and 200 more/)
  assert.ok(body.includes(`[CLA.md version 1.0](https://github.com/future-agi/future-agi/blob/${REVISION}/CLA.md)`))
  assert.ok(body.includes(CLA.sha256.slice(0, 12)))
  assert.ok(body.includes(`\n${SIGN_PHRASE}\n`))
  for (const text of [
    'Sign personally once per repository and version', 'other open pull requests', 'commercial products without payment',
    'legal@futureagi.com privately', '#signing-for-a-company', 'co-author trailers', 'Employment and contractor IP agreements',
    'Public membership is optional', 'bot authors and commit authors it confirms as public members',
    'collaborators with write, maintain or admin access',
    'A maintainer makes the final check', '#what-is-recorded', 'Git history are public', 'https://futureagi.com/privacy/',
    'privacy@futureagi.com',
  ]) {
    assert.ok(body.includes(text), text)
    assert.ok(body.indexOf(text) < body.indexOf(SIGN_PHRASE), text)
  }
  assert.doesNotMatch(body, /name it in a separate comment|or sign once|change the commit author to the person responsible/i)
  assert.doesNotMatch(body, /thank you/i)
  assert.ok(renderStatus(verdict).length <= 140)
  assert.ok(renderComment(verdict, CLA, 'not-a-sha').includes('(https://github.com/future-agi/future-agi/blob/main/CLA.md)'))
})
