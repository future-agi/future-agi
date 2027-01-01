package tenancy

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ErrNoLastKnownGood: the org's config cannot be loaded and no earlier
// version was, so its policy cannot be evaluated (policy_unavailable).
var ErrNoLastKnownGood = errors.New("mcp config cannot be loaded and there is no last-known-good version")

// Pool is one org's servers (mcp.TenantPool). Its entries map and policy
// snapshot are replaced whole, so readers never lock.
type Pool struct {
	org string
	m   *Manager

	mu       sync.Mutex // serializes apply, ready and close
	syncMu   sync.Mutex // serializes store reads with apply and seen updates
	drainMu  sync.Mutex // leaf lock guarding draining only (never acquires e.mu or p.mu)
	draining map[*entry]struct{}
	entries  atomic.Pointer[map[string]*entry]
	loadErrs atomic.Pointer[map[string]string]
	// changedApps are the servers of the config that are not served because
	// their app has left the catalog or changed, with the reason.
	changedApps atomic.Pointer[map[string]string]
	snapshot    atomic.Pointer[tenant.OrgConfig]
	// seen is the store's config pointer this pool last evaluated, and
	// accepted whether any version has loaded (last-known-good exists).
	seen     atomic.Pointer[tenant.OrgConfig]
	accepted atomic.Bool
	closed   bool

	gen   atomic.Uint64 // bumped on every change the list cache must see
	cache listCache
}

func newPool(m *Manager, org string) *Pool {
	p := &Pool{org: org, m: m, draining: map[*entry]struct{}{}}
	empty := map[string]*entry{}
	p.entries.Store(&empty)
	return p
}

// OrgID is the org the pool serves.
func (p *Pool) OrgID() string { return p.org }

func (p *Pool) touch() { p.gen.Add(1) }

func (p *Pool) current() map[string]*entry { return *p.entries.Load() }

func (p *Pool) addDraining(e *entry) {
	p.drainMu.Lock()
	p.draining[e] = struct{}{}
	p.drainMu.Unlock()
}

func (p *Pool) removeDraining(e *entry) {
	p.drainMu.Lock()
	delete(p.draining, e)
	p.drainMu.Unlock()
}

func (p *Pool) drainingEntries() []*entry {
	p.drainMu.Lock()
	defer p.drainMu.Unlock()
	if len(p.draining) == 0 {
		return nil
	}
	out := make([]*entry, 0, len(p.draining))
	for e := range p.draining {
		out = append(out, e)
	}
	return out
}

// apply makes the pool serve specs. A config with load errors is refused
// whole: the pool keeps its last-known-good version and reports the errors,
// or, with no earlier version, returns ErrNoLastKnownGood. Otherwise only the
// servers whose upstream fingerprint changed, or that were added or removed,
// are rebuilt; the rest keep their clients and take the new spec, and the
// policy snapshot is swapped atomically.
func (p *Pool) apply(specs map[string]spec, errs map[string]error, snapshot *tenant.OrgConfig, adopt map[string]mcp.UpstreamClient) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return errors.New("pool closed")
	}
	var loadMsgs *map[string]string
	if len(errs) > 0 {
		msgs := make(map[string]string, len(errs))
		var fatal []error
		for id, err := range errs {
			msg := err.Error()
			if strings.HasPrefix(msg, "catalog_disabled:") {
				msgs[id] = msg
				continue
			}
			msgs[id] = "config_invalid: " + withoutAddresses(msg)
			fatal = append(fatal, err)
		}
		loadMsgs = &msgs
		if len(fatal) > 0 {
			// A sibling server's config error keeps last-known-good for healthy
			// servers, but must never suppress K2 credential/admission
			// enforcement on draining entries.
			p.sweepDraining(specs, snapshot)
			p.loadErrs.Store(loadMsgs)
			p.touch()
			if !p.accepted.Load() {
				return fmt.Errorf("%w: %v", ErrNoLastKnownGood, errors.Join(fatal...))
			}
			return nil
		}
	}
	cur := p.current()
	next := make(map[string]*entry, len(specs))
	start := make(map[*entry]mcp.UpstreamClient)
	for id, sp := range specs {
		old := cur[id]
		// The same policy every later use asks, for the binding the old
		// entry's clients were built for. Only its offline inventory is kept.
		verdict := p.admitSpec(sp, old)
		sp.inventory = verdict.Tools
		switch {
		case old == nil:
			e := newEntry(p, sp)
			next[id] = e
			start[e] = adopt[id]
		case verdict.Denial != nil:
			// A refused or re-bound replacement must not retain the old client
			// while the new entry waits for a connection that cannot occur.
			e := newEntry(p, sp)
			next[id] = e
			p.retireLocked(old, false)
			start[e] = nil
		case old.isRetired() || old.spec().credentialFP != sp.credentialFP:
			e := newEntry(p, sp)
			// Keep the tool inventory so existing sessions receive auth_required,
			// not tool-not-found, while a new credential is being connected.
			old.mu.Lock()
			e.mu.Lock()
			if len(e.tools) == 0 {
				e.tools = slices.Clone(old.tools)
			}
			e.resources, e.prompts = slices.Clone(old.resources), slices.Clone(old.prompts)
			e.mu.Unlock()
			old.mu.Unlock()
			next[id] = e
			p.retireLocked(old, false)
			start[e] = nil
		case old.spec().fp == sp.fp:
			old.takeSpec(sp)
			old.dropPendingUnless(sp.fp)
			next[id] = old
		case !old.connected():
			e := newEntry(p, sp)
			next[id] = e
			p.retireLocked(old, false)
			start[e] = nil
		default:
			old.dropPendingUnless(sp.fp)
			if pending := old.pendingWithFP(sp.fp); pending != nil {
				pending.takeSpec(sp)
			} else {
				pending := newEntry(p, sp)
				old.setPending(pending)
				start[pending] = nil
			}
			next[id] = old
		}
	}
	for id, old := range cur {
		if _, kept := next[id]; !kept {
			p.retireLocked(old, true)
		}
	}
	p.sweepDraining(specs, snapshot)
	p.entries.Store(&next)
	p.loadErrs.Store(loadMsgs)
	p.snapshot.Store(snapshot)
	p.accepted.Store(true)
	p.touch()
	// Register every new entry and pending replacement before a factory can
	// authenticate. A prior revoke is caught by run's authorization; a later
	// revoke can find and cancel the entry through invalidateCredentials.
	for e, adopted := range start {
		go e.run(adopted)
	}
	return nil
}

// ready is an entry's report that it connected and listed its tools: a
// current entry is published; a pending replacement takes its server's place
// and the entry it replaces is closed; a stale one is closed.
func (p *Pool) ready(e *entry) {
	p.mu.Lock()
	defer p.mu.Unlock()
	cur := p.current()
	old := cur[e.id]
	switch {
	case old == e && !p.closed && !e.isRetired():
		p.publish(e)
	case old != nil && old.isPending(e) && !p.closed && !e.isRetired():
		// Register old in draining BEFORE swapping p.entries (and publish e in
		// p.entries BEFORE clearing old.pending) so a concurrent
		// invalidateCredentials always finds both old and e with zero K2 window.
		// Lock order stays strictly p.mu -> old.mu -> p.drainMu.
		old.mu.Lock()
		if !old.retired {
			p.addDraining(old)
		}
		old.mu.Unlock()
		next := maps.Clone(cur)
		next[e.id] = e
		p.entries.Store(&next)
		old.setPending(nil)
		p.publish(e)
		cfg, known := p.storeConfig()
		canDrain := old.spec().credentialFP == e.spec().credentialFP &&
			old.refusalFor(cfg, known) == nil &&
			(old.spec().source == SourceStatic || !known || old.reasonIn(cfg) == "")
		if canDrain {
			old.drain()
		} else {
			p.retireLocked(old, false)
		}
		// Re-check store state after publishing e and settling old so any
		// revocation or admission refusal that raced entries.Store /
		// old.setPending(nil) / old.drain() is enforced on both old and e.
		cfg2, known2 := p.storeConfig()
		if canDrain && (old.refusalFor(cfg2, known2) != nil || (old.spec().source != SourceStatic && known2 && old.reasonIn(cfg2) != "")) {
			p.retireLocked(old, false)
		}
		if e.refusalFor(cfg2, known2) != nil || (e.spec().source != SourceStatic && known2 && e.reasonIn(cfg2) != "") {
			if latest := p.current(); latest[e.id] == e {
				trimmed := maps.Clone(latest)
				delete(trimmed, e.id)
				p.entries.Store(&trimmed)
			}
			p.retireLocked(e, true)
		}
	default:
		e.retire()
	}
	p.touch()
}

// publish hands a static server's current client to the MCP server.
func (p *Pool) publish(e *entry) {
	if e.spec().source != SourceStatic || p.m.opts.Publish == nil {
		return
	}
	if c, err := e.sharedClient(); err == nil {
		e.serverOwned.Store(p.m.opts.Publish(e.id, c))
	}
}

// retireLocked closes an entry; removed says the server left the pool, so a
// static server is unpublished.
func (p *Pool) retireLocked(e *entry, removed bool) {
	if removed && e.spec().source == SourceStatic && p.m.opts.Publish != nil {
		p.m.opts.Publish(e.id, nil)
	}
	e.retire()
	p.touch()
}

// waitFirst waits, up to d, for every server's first connect attempt, so a
// request right after a push sees the servers it just configured.
func (p *Pool) waitFirst(d time.Duration) {
	if d <= 0 {
		return
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	for _, e := range p.current() {
		select {
		case <-e.firstDone:
		case <-timer.C:
			return
		}
	}
}

// close retires every entry at shutdown; a shared client the MCP server
// owns is left open for the server's Shutdown, which closes it and waits.
func (p *Pool) close() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.closed = true
	for _, e := range p.current() {
		if e.serverOwned.Load() {
			e.detachShared()
		}
		p.retireLocked(e, false)
	}
	for _, e := range p.drainingEntries() {
		p.retireLocked(e, false)
	}
	empty := map[string]*entry{}
	p.entries.Store(&empty)
}

// Servers returns every server, sorted by id, with a row for each server
// the current config refused (its last_error is the load error) and for each
// that is not served because of its app (changedApps).
func (p *Pool) Servers() []mcp.PoolServer {
	cur := p.current()
	var errs map[string]string
	if e := p.loadErrs.Load(); e != nil {
		errs = *e
	}
	out := make([]mcp.PoolServer, 0, len(cur)+len(errs))
	for _, e := range cur {
		ps := e.status()
		if msg, ok := errs[ps.ID]; ok {
			ps.LastError = msg
		}
		out = append(out, ps)
	}
	for id, msg := range errs {
		if _, ok := cur[id]; !ok {
			out = append(out, mcp.PoolServer{ID: id, Source: SourceOrg, LastError: msg})
		}
	}
	if changed := p.changedApps.Load(); changed != nil {
		for id, why := range *changed {
			if _, ok := cur[id]; !ok && errs[id] == "" {
				out = append(out, mcp.PoolServer{ID: id, Source: SourceOrg, LastError: "not served: " + why})
			}
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// Server returns one server by id.
func (p *Pool) Server(id string) (mcp.PoolServer, bool) {
	e := p.current()[id]
	if e == nil {
		return mcp.PoolServer{}, false
	}
	return e.status(), true
}

// ClientAdmission is the credential-lookup gate (mcp.ClientAdmissionPool). It
// asks the admission policy now, for the server's current binding in the
// store, and answers nothing from an earlier evaluation.
func (p *Pool) ClientAdmission(serverID string) *mcp.Denial {
	e := p.current()[serverID]
	if e == nil {
		return mcp.CredentialUnavailable()
	}
	cfg, known := p.storeConfig()
	return e.refusalFor(cfg, known)
}

// Client returns serverID's client for one credential identity (see
// mcp.TenantPool). Calls through it default to the server's timeout_ms.
func (p *Pool) Client(serverID, credKey string, auth mcp.AuthOverride) (mcp.UpstreamClient, error) {
	e := p.current()[serverID]
	if e == nil {
		return nil, fmt.Errorf("mcp server %q is not in org %q's pool", serverID, p.org)
	}
	if err := e.authorize(); err != nil {
		return nil, err
	}
	sp := e.spec()
	var (
		c    mcp.UpstreamClient
		err  error
		user bool
	)
	switch {
	case sp.builtin != "":
		c, err = e.sharedClient() // a built-in server has no per-user credential
	case sp.perUser && credKey == "":
		return nil, mcp.CredentialRequired(serverID, "no_user_identity")
	case sp.perUser && authFromOverride(auth).Type == "":
		// A verified person id selects a credential; it is not one. Check the
		// effective credential before building or consulting cached clients.
		return nil, mcp.CredentialRequired(serverID, "no_token")
	case credKey == "" && len(auth.Header) == 0:
		c, err = e.sharedClient()
	default:
		user = true
		c, err = e.userClientFor(credKey, auth)
	}
	if err != nil {
		var refusal *mcp.Denial
		if errors.As(err, &refusal) {
			return nil, refusal
		}
		// An upstream throttle is not a credential failure.
		var limited *ratelimit.Error
		if errors.As(err, &limited) {
			return nil, limited
		}
		if sp.credentialRequired && !user {
			return nil, e.notConnected()
		}
		if sp.credentialRequired {
			return nil, mcp.CredentialRequired(serverID, "needs_reauth")
		}
		return nil, err
	}
	if err := e.authorize(); err != nil {
		return nil, err
	}
	return &timeoutClient{UpstreamClient: c, timeout: time.Duration(sp.timeoutMs) * time.Millisecond, entry: e, userKey: credKey, user: user}, nil
}

// CachedList returns the cached list for key (mcp.TenantPool).
func (p *Pool) CachedList(key mcp.ListCacheKey, build func() []mcp.Tool) []mcp.Tool {
	return p.cache.get([2]uint64{p.gen.Load(), 0}, key, build)
}

// --- small entry helpers used by apply and ready ---

func (e *entry) isRetired() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.retired
}

func (e *entry) connected() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.client != nil || len(e.users) > 0 || e.spec().perUser
}

func (e *entry) setPending(pending *entry) {
	e.mu.Lock()
	e.pending = pending
	e.mu.Unlock()
}

func (e *entry) isPending(other *entry) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.pending == other
}

func (p *Pool) sweepDraining(specs map[string]spec, snapshot *tenant.OrgConfig) {
	for _, d := range p.drainingEntries() {
		if d.spec().source != SourceStatic && snapshot != nil {
			if d.reasonIn(snapshot) != "" || d.refusalFor(snapshot, true) != nil {
				d.retire()
				continue
			}
		}
		sp, exists := specs[d.id]
		if !exists ||
			sp.credentialFP != d.spec().credentialFP ||
			credentialReason(sp.credentialState, sp.credentialExpiry, p.m.now()) != "" ||
			p.admitSpec(sp, d).Denial != nil {
			d.retire()
		}
	}
}

func (e *entry) pendingWithFP(fp string) *entry {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.pending != nil && e.pending.spec().fp == fp {
		return e.pending
	}
	return nil
}

// dropPendingUnless retires a pending replacement built for another
// fingerprint than fp.
func (e *entry) dropPendingUnless(fp string) {
	e.mu.Lock()
	pending := e.pending
	if pending != nil && pending.spec().fp != fp {
		e.pending = nil
	} else {
		pending = nil
	}
	e.mu.Unlock()
	if pending != nil {
		pending.retire()
	}
}
