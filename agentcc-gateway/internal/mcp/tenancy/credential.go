package tenancy

import (
	"cmp"
	"context"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Credential identity is independent of connection health and policy loading.
// In particular an invalid sibling server cannot preserve a superseded secret
// through the pool's last-known-good policy behavior.
func credentialFingerprint(s tenant.MCPServerSettings) string {
	return fingerprint([]any{s.Credential, s.Auth})
}

func credentialReason(state, expiry string, now time.Time) string {
	if state != "" && state != "active" {
		return state
	}
	if expiry != "" {
		deadline, err := time.Parse(time.RFC3339Nano, expiry)
		if err != nil || !now.Before(deadline) {
			return "expired"
		}
	}
	return ""
}

func (e *entry) credentialReason() string {
	sp := e.spec()
	if reason := credentialReason(sp.credentialState, sp.credentialExpiry, e.pool.m.now()); reason != "" {
		return reason
	}
	if sp.source == SourceStatic || e.pool.m.opts.Store == nil {
		return ""
	}
	return e.reasonIn(e.pool.m.opts.Store.Get(e.pool.org))
}

// reasonIn reads only the supplied snapshot, including inside a store write.
func (e *entry) reasonIn(cfg *tenant.OrgConfig) string {
	sp := e.spec()
	if cfg == nil || cfg.MCP == nil || !cfg.MCP.Enabled {
		return mcp.ServerOff
	}
	if sp.source == SourceManaged {
		c := managedCredential(cfg, e.id)
		if c != nil {
			if reason := credentialReason(c.State, c.ExpiresAt, e.pool.m.now()); reason != "" {
				return reason
			}
		}
		if fingerprint(c) != sp.credentialFP {
			return "superseded"
		}
		return ""
	}
	s, ok := cfg.MCPServer(e.id)
	if !ok || !s.Enabled {
		return mcp.ServerOff
	}
	if reason := credentialReason(s.CredentialState, s.Credential.ExpiresAt, e.pool.m.now()); reason != "" {
		return reason
	}
	if credentialFingerprint(s) != sp.credentialFP {
		return "superseded"
	}
	return ""
}

// credentialRequired refuses a call for the reason that the server's
// credential cannot be used. One that an admin stored is named as that.
func (e *entry) credentialRequired(reason string) error {
	if sp := e.spec(); sp.stored() {
		if !sp.credentialKnown && reason != mcp.ServerOff {
			reason = mcp.StoredMissing
		}
		return mcp.StoredCredentialRequired(e.id, reason)
	}
	return mcp.CredentialRequired(e.id, reason)
}

// notConnected is credentialRequired for a server that has no connection: by
// what happened when it was tried last.
func (e *entry) notConnected() error {
	if !e.spec().stored() {
		return e.credentialRequired("needs_reauth")
	}
	e.mu.Lock()
	failure := e.lastFailure
	e.mu.Unlock()
	return e.credentialRequired(cmp.Or(failure, mcp.StoredNotConnected))
}

// authorize runs before every send and every client construction. The
// admission policy is asked first, every time, about the server's current
// binding in the store (see admission.go); its refusal, not a superseded
// credential, is what the caller sees.
func (e *entry) authorize() error {
	cfg, known := e.pool.storeConfig()
	if refusal := e.refusalFor(cfg, known); refusal != nil {
		return refusal
	}
	if reason := e.credentialReason(); reason != "" {
		e.retire()
		return e.credentialRequired(reason)
	}
	e.mu.Lock()
	retired := e.retired
	e.mu.Unlock()
	if retired {
		return e.credentialRequired("superseded")
	}
	return nil
}

// Invalidation is ordered with store writes and happens before they return.
// It does not read the store or wait for an upstream close. Dispatch also
// checks current state, including entries whose build raced this callback.
func (m *Manager) invalidateCredentials(org string, cfg *tenant.OrgConfig) {
	m.mu.Lock()
	p := m.pools[org]
	m.mu.Unlock()
	if p == nil {
		return
	}
	checkEntry := func(e *entry) {
		if e.reasonIn(cfg) != "" {
			e.retire()
		}
		// A binding the admission policy now refuses (a changed catalog_ref or
		// URL included) ends the entry too, synchronously with the write.
		_ = e.refusalFor(cfg, true)
	}
	for _, e := range p.current() {
		e.mu.Lock()
		pending := e.pending
		e.mu.Unlock()
		checkEntry(e)
		if pending != nil {
			checkEntry(pending)
		}
	}
	for _, e := range p.drainingEntries() {
		checkEntry(e)
	}
}

// Expiry does not require a follow-up push or call. The deadline check on each
// call remains authoritative if a timer is delayed by scheduling.
func (e *entry) watchExpiry() {
	expiry := e.spec().credentialExpiry
	if expiry == "" {
		return
	}
	deadline, err := time.Parse(time.RFC3339Nano, expiry)
	if err != nil {
		e.retire()
		return
	}
	timer := time.NewTimer(deadline.Sub(e.pool.m.now()))
	defer timer.Stop()
	select {
	case <-e.ctx.Done():
	case <-timer.C:
		e.retire()
	}
}

// begin binds an operation to the lifetime of the exact client handed out by
// Client. A retained handle never follows a replacement implicitly. Revocation
// cancels calls already in flight; bytes sent before it cannot be recalled.
func (t *timeoutClient) begin(ctx context.Context) (context.Context, func(), error) {
	if t.entry == nil {
		if t.grant == nil {
			return ctx, func() {}, nil
		}
		if err := t.finish(ctx, nil); err != nil {
			return nil, nil, err
		}
		call, cancel := context.WithCancel(ctx)
		stop := context.AfterFunc(t.life, cancel)
		if t.life.Err() != nil {
			cancel()
		}
		call = mcp.GuardUpstreamNotifications(call, func() error { return t.finish(call, nil) })
		return call, func() { stop(); cancel() }, nil
	}
	e := t.entry
	if err := e.authorize(); err != nil {
		return nil, nil, err
	}
	e.mu.Lock()
	current := e.client == t.UpstreamClient
	life := e.ctx
	var check func(context.Context) error
	var personal *userClient
	if t.user {
		uc := e.users[t.userKey]
		current = uc != nil && uc.client == t.UpstreamClient && !userExpired(uc.life, uc.expires, t.entry.pool.m.now())
		if current {
			life, check, personal = uc.ctx, uc.check, uc
		}
	}
	if e.retired || e.draining || !current {
		e.mu.Unlock()
		return nil, nil, e.credentialRequired("superseded")
	}
	e.inflight++
	call, cancel := context.WithCancel(ctx)
	stop := context.AfterFunc(life, cancel)
	if life.Err() != nil {
		cancel()
	}
	e.mu.Unlock()
	cleanup := func() {
		stop()
		cancel()
		e.endInFlight()
	}
	if check != nil {
		if err := check(call); err != nil {
			cleanup()
			e.dropUser(t.userKey, personal)
			return nil, nil, err
		}
	}
	if life.Err() != nil {
		cleanup()
		return nil, nil, e.credentialRequired("superseded")
	}
	call = mcp.GuardUpstreamNotifications(call, func() error { return t.finish(call, nil) })
	return call, cleanup, nil
}

func (t *timeoutClient) finish(ctx context.Context, err error) error {
	if t.grant != nil {
		if t.life.Err() != nil {
			return mcp.CredentialRequired(t.server, "needs_reauth")
		}
		if t.grant.Check != nil {
			if refusal := t.grant.Check(ctx); refusal != nil {
				return refusal
			}
		}
		if t.life.Err() != nil {
			return mcp.CredentialRequired(t.server, "needs_reauth")
		}
	}
	if t.entry == nil {
		return err
	}
	if refusal := t.entry.authorize(); refusal != nil {
		return refusal
	}
	e := t.entry
	e.mu.Lock()
	current := !e.retired && e.client == t.UpstreamClient
	var personal *userClient
	if t.user {
		personal = e.users[t.userKey]
		current = !e.retired && personal != nil && personal.client == t.UpstreamClient && !userExpired(personal.life, personal.expires, e.pool.m.now())
	}
	e.mu.Unlock()
	if !current {
		return e.credentialRequired("superseded")
	}
	// Redis is outside the entry lock. Recheck the same local identity after
	// the distributed fence so replacement cannot make an old result current.
	if personal != nil && personal.check != nil {
		if refusal := personal.check(ctx); refusal != nil {
			return refusal
		}
	}
	if checked, ok := t.UpstreamClient.(interface{ CheckCredential(context.Context) error }); ok {
		if refusal := checked.CheckCredential(ctx); refusal != nil {
			return refusal
		}
	}
	e.mu.Lock()
	current = !e.retired && e.client == t.UpstreamClient
	if t.user {
		current = !e.retired && e.users[t.userKey] == personal && !userExpired(personal.life, personal.expires, e.pool.m.now())
	}
	e.mu.Unlock()
	if !current {
		return e.credentialRequired("superseded")
	}
	// The server took the credential when the connection was made, and refuses it
	// now. The connection stays: another call may still run on it, and the server
	// may refuse this call only.
	if err != nil && !t.user && e.spec().stored() && mcp.StoredFailure(err) == mcp.StoredRefused {
		return e.credentialRequired(mcp.StoredRefused)
	}
	return err
}
