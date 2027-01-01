package tenancy

import (
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// listClock is a client that reads its server's lists again by itself, after an interval
// and when the server announces a change (mcp.Client). Whoever keeps a copy of the lists
// takes them over right after such a reading. With a clock of its own, of the same length
// and started at the same time, a copy would be one interval behind.
type listClock interface {
	SetOnListsRead(func())
	SetToolsCacheTTL(time.Duration)
}

// listClockOf is c's clock, or nil when c lists on request only.
func listClockOf(c mcp.UpstreamClient) listClock {
	for c != nil {
		switch u := c.(type) {
		case listClock:
			return u
		case interface{ Unwrap() *mcp.Client }:
			if client := u.Unwrap(); client != nil {
				return client
			}
			return nil
		case interface{ Upstream() mcp.UpstreamClient }:
			c = u.Upstream()
		default:
			return nil
		}
	}
	return nil
}

func (sp spec) cacheTTL() time.Duration { return time.Duration(sp.cacheTTLSeconds) * time.Second }

// takeSpec replaces the settings of a server that keeps its connections,
// propagating updated per-call settings (timeout_ms, forward_headers) and any
// new tools_cache_ttl_seconds to live clients without disturbing in-flight calls.
func (e *entry) takeSpec(sp spec) {
	prev := e.sp.Swap(&sp)
	ttlChanged := prev.cacheTTLSeconds != sp.cacheTTLSeconds
	e.mu.Lock()
	clients := make([]mcp.UpstreamClient, 0, len(e.users)+1)
	if e.client != nil {
		clients = append(clients, e.client)
	}
	for _, uc := range e.users {
		clients = append(clients, uc.client)
	}
	e.mu.Unlock()
	for _, c := range clients {
		mcp.SetUpstreamCallSettings(c, sp.client.Call)
		if ttlChanged {
			if clock := listClockOf(c); clock != nil {
				clock.SetToolsCacheTTL(sp.cacheTTL())
			}
		}
	}
	if ttlChanged {
		signal(e.newTTL)
	}
}

// syncCallSettings ensures a newly connected client receives any per-call
// settings saved while it was being built.
func (e *entry) syncCallSettings(c mcp.UpstreamClient) {
	mcp.SetUpstreamCallSettings(c, e.spec().client.Call)
}

// syncClientSettings ensures a newly installed client receives the latest
// per-call settings and any tools_cache_ttl_seconds changed since appliedTTL
// while it was connecting or listing (preserving any factory-configured default
// TTL when cacheTTLSeconds has not changed). Safe to call under e.mu.
func (e *entry) syncClientSettings(c mcp.UpstreamClient, appliedTTL int) {
	now := e.spec()
	mcp.SetUpstreamCallSettings(c, now.client.Call)
	if now.cacheTTLSeconds != appliedTTL {
		if clock := listClockOf(c); clock != nil {
			clock.SetToolsCacheTTL(now.cacheTTL())
		}
	}
}

// follow calls read after each reading of the lists of c, which was built with the
// settings sp, and reports whether c has a clock.
func (e *entry) follow(c mcp.UpstreamClient, sp spec, read func()) bool {
	follows, _ := e.followWithTTL(c, sp, read)
	return follows
}

func (e *entry) followWithTTL(c mcp.UpstreamClient, sp spec, read func()) (bool, int) {
	clock := listClockOf(c)
	if clock == nil {
		return false, sp.cacheTTLSeconds
	}
	clock.SetOnListsRead(read)
	appliedTTL := sp.cacheTTLSeconds
	if now := e.spec(); now.cacheTTLSeconds != appliedTTL { // changed while c was built
		clock.SetToolsCacheTTL(now.cacheTTL())
		appliedTTL = now.cacheTTLSeconds
	}
	return true, appliedTTL
}

// signal wakes the reader of ch once, however often it is called before that.
func signal(ch chan struct{}) {
	select {
	case ch <- struct{}{}:
	default:
	}
}
