package server

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

// PII redaction of span content at ingest.
//
// Every request is scrubbed once, in prepareExportAttempt, after routing and
// the project stamp and before the final price: from then on each
// ResourceSpans carries its final fi.project_id, and every sink (span rows,
// curated traces, trajectory items, the observed catalog, dead-letter files,
// usage bytes) is built from the scrubbed pdata.
//
// The decision is per ResourceSpans, from its project's setting as
// Authenticator.ProjectPIIRedactions reads it:
//
//   - fresh and off: not walked at all;
//   - fresh and on: scrubbed (piiscrub.ScrubResourceSpans);
//   - stale, with the last successful read at most piiStaleGrace old: the
//     last value read decides. This includes a known setting whose read
//     failed while the primary is unavailable, which auth reports as stale;
//   - any other reading (never read, refresh failed with no known setting,
//     out of scope, or stale for longer): unresolved.
//
// A request whose projects are all unresolved is refused as retryable (HTTP
// 503 with Retry-After, gRPC UNAVAILABLE), and nothing of it is stored. In a
// request with some resolved projects, the resources of unresolved projects
// are removed and reported through OTLP partial success; the rest is stored.
// A project is stored as sent only on a fresh off reading, or a stale off
// reading within piiStaleGrace: redaction turned on after the last successful
// read takes effect once a read succeeds, or after piiStaleGrace at most.
//
// A panic or error in the walk refuses the whole request as retryable. Neither
// a value nor a panic value is ever logged or put in a message.

// PIIScrubMode is FI_PII_SCRUB.
type PIIScrubMode uint8

const (
	// PIIScrubOff scrubs nothing. It is the zero value, so a Server built
	// without WithPIIScrub does not scrub; the collector binary always
	// passes the mode it read (enforce unless FI_PII_SCRUB=off).
	PIIScrubOff PIIScrubMode = iota
	// PIIScrubEnforce scrubs the content of every project whose redaction is
	// on.
	PIIScrubEnforce
)

func (m PIIScrubMode) String() string {
	switch m {
	case PIIScrubOff:
		return "off"
	case PIIScrubEnforce:
		return "enforce"
	}
	return fmt.Sprintf("PIIScrubMode(%d)", int(m))
}

// ParsePIIScrubMode parses FI_PII_SCRUB: "off" or "enforce", any letter case
// and surrounding space; unset or empty is enforce. Any other value is an
// error, never off.
func ParsePIIScrubMode(v string) (PIIScrubMode, error) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "enforce":
		return PIIScrubEnforce, nil
	case "off":
		return PIIScrubOff, nil
	}
	return PIIScrubEnforce, errors.New("FI_PII_SCRUB must be off or enforce")
}

// ParsePIIScrubForce parses FI_PII_SCRUB_FORCE: "all" scrubs requests that
// carry no authentication (standalone use, no per-project setting) as if
// every project had redaction on; unset or empty leaves them unscrubbed. Any
// other value is an error.
func ParsePIIScrubForce(v string) (bool, error) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "":
		return false, nil
	case "all":
		return true, nil
	}
	return false, errors.New("FI_PII_SCRUB_FORCE must be all or unset")
}

// PIIScrubConfig is the PII scrub configuration of a Server.
type PIIScrubConfig struct {
	Mode PIIScrubMode
	// ForceAll scrubs every resource of a request with no authentication
	// result. It has no effect when Mode is PIIScrubOff, and none on
	// authenticated requests, which follow their projects' settings.
	ForceAll bool
}

// WithPIIScrub sets the server's PII scrub configuration. Without it the
// server scrubs nothing.
func WithPIIScrub(cfg PIIScrubConfig) Option { return Option{piiScrub: &cfg} }

// piiStaleGrace is how old the last successful read of a stale setting may
// be and still decide.
const piiStaleGrace = 10 * time.Minute

// piiMaxProjectStats bounds the projects counted one by one; the counters of
// projects past it are added under piiOtherProjects.
const piiMaxProjectStats = 4096

const (
	piiOtherProjects  = "other"
	piiNoProject      = "none"
	piiProjectIDAttr  = "fi.project_id"
	piiPartialMessage = "spans rejected: the PII redaction setting of their project could not be read; nothing of them was stored"
)

var (
	// rejectPIIUnresolved: no project of the request has a PII setting that
	// may be used. Retry once the settings can be read.
	rejectPIIUnresolved = &rejection{reason: "pii_settings", kind: rejectBusy, retryAfter: "5",
		msg: "project PII redaction settings temporarily unavailable, retry later"}
	// rejectPIIScrub: the scrub could not finish. Nothing was stored.
	rejectPIIScrub = &rejection{reason: "pii_scrub", kind: rejectBusy, retryAfter: "5",
		msg: "content redaction temporarily unavailable, retry later"}
)

// piiScrubber is the Server's PII scrub state.
type piiScrubber struct {
	cfg PIIScrubConfig
	// settings reads the PII settings of ids; nil: s.auth.ProjectPIIRedactions.
	// Tests replace it.
	settings func(ctx context.Context, cacheKey string, result *auth.ResolveResult, ids []string) map[string]auth.PIIReading
	// walk scrubs one ResourceSpans; nil: piiscrub.ScrubResourceSpansWithStats.
	// Tests replace it.
	walk  func(ptrace.ResourceSpans, *piiscrub.Cache) (piiscrub.ResourceStats, error)
	stats piiStats
}

// piiAction is what is done to the resources of one project.
type piiAction uint8

const (
	piiSkip piiAction = iota
	piiRedact
	piiUnresolved
)

// piiActionFor applies the flag policy to one reading.
func piiActionFor(r auth.PIIReading) piiAction {
	switch {
	case r.State == auth.PIIFresh:
	case r.State == auth.PIIStale && r.Age >= 0 && r.Age <= piiStaleGrace:
	default:
		return piiUnresolved
	}
	if r.Enabled {
		return piiRedact
	}
	return piiSkip
}

// piiOutcome is what the scrub did to one request. Its counters are recorded
// only when the request's preparation succeeds (recordPIIOutcome).
type piiOutcome struct {
	// rejectedSpans are the spans of unresolved projects removed from the
	// request, reported through partial success.
	rejectedSpans int64
	projects      map[string]*piiProjectDelta
}

type piiProjectDelta struct {
	scrubbed, dropped, unscannable int64
	unresolved                     string // the reading's state; "" when resolved
}

func (o *piiOutcome) project(id string) *piiProjectDelta {
	if o.projects == nil {
		o.projects = make(map[string]*piiProjectDelta)
	}
	d := o.projects[id]
	if d == nil {
		d = &piiProjectDelta{}
		o.projects[id] = d
	}
	return d
}

// scrubPII scrubs an authenticated request per project. It returns the
// outcome, or a retryable refusal when nothing of the request may be stored.
// A panic anywhere in it is a retryable refusal; td must then not be used.
func (s *Server) scrubPII(ctx context.Context, ck string, result *auth.ResolveResult, td ptrace.Traces) (out piiOutcome, rej *rejection) {
	if s.pii.cfg.Mode != PIIScrubEnforce || td.ResourceSpans().Len() == 0 {
		return piiOutcome{}, nil
	}
	defer s.recoverPIIScrub(&out, &rej)
	ids := piiProjectIDs(td)
	readings := s.piiReadings(ctx, ck, result, ids)
	actions := make(map[string]piiAction, len(ids))
	states := make(map[string]string, len(ids))
	redact, unresolved := 0, 0
	for _, id := range ids {
		reading, ok := readings[id]
		action := piiUnresolved
		if ok {
			action = piiActionFor(reading)
		}
		actions[id] = action
		switch action {
		case piiRedact:
			redact++
		case piiUnresolved:
			unresolved++
			states[id] = reading.State.String()
			if !ok {
				states[id] = "missing"
			}
		}
	}
	if redact == 0 && unresolved == 0 {
		// Every project is fresh and off: nothing is walked.
		return piiOutcome{}, nil
	}
	if unresolved == len(ids) {
		s.recordPIIRefusal(states)
		return piiOutcome{}, rejectPIIUnresolved
	}
	out, rej = s.applyPII(td, actions)
	if rej != nil {
		return piiOutcome{}, rej
	}
	for id, state := range states {
		out.project(id).unresolved = state
	}
	if out.rejectedSpans > 0 && s.refusalLog.Allow("pii_unresolved", time.Now()) {
		s.log.Warn("spans of projects whose PII redaction setting could not be read were not stored",
			"event", "pii_settings_unresolved_drop", "projects", unresolved, "spans", out.rejectedSpans)
	}
	return out, nil
}

// scrubPIIUnauthenticated scrubs a request with no authentication result.
// Such a request has no project settings, so it is scrubbed only when
// FI_PII_SCRUB_FORCE=all, and then in full.
func (s *Server) scrubPIIUnauthenticated(td ptrace.Traces) (out piiOutcome, rej *rejection) {
	if s.pii.cfg.Mode != PIIScrubEnforce || !s.pii.cfg.ForceAll || td.ResourceSpans().Len() == 0 {
		return piiOutcome{}, nil
	}
	defer s.recoverPIIScrub(&out, &rej)
	ids := piiProjectIDs(td)
	actions := make(map[string]piiAction, len(ids))
	for _, id := range ids {
		actions[id] = piiRedact
	}
	return s.applyPII(td, actions)
}

// recoverPIIScrub, deferred by the scrub entry points, turns a panic into a
// retryable refusal of the whole request. It must be the deferred call
// itself, so that its recover stops the panic.
func (s *Server) recoverPIIScrub(out *piiOutcome, rej **rejection) {
	p := recover()
	if p == nil {
		return
	}
	// The panic value can quote what was being scanned: only its type is
	// logged.
	s.recordPIIWalkFailure()
	s.log.Error("PII scrub failed; request refused as retryable",
		"event", "pii_scrub_failed", "cause", "panic", "panic_type", fmt.Sprintf("%T", p))
	*out, *rej = piiOutcome{}, rejectPIIScrub
}

// applyPII removes the resources of unresolved projects and scrubs those of
// redacting ones, with one cache per project. An error of the walk is a
// retryable refusal of the whole request; td must then not be used. Its
// callers recover a panic (recoverPIIScrub).
func (s *Server) applyPII(td ptrace.Traces, actions map[string]piiAction) (out piiOutcome, rej *rejection) {
	walk := s.pii.walk
	if walk == nil {
		walk = piiscrub.ScrubResourceSpansWithStats
	}
	caches := make(map[string]*piiscrub.Cache)
	var walkErr error
	td.ResourceSpans().RemoveIf(func(rs ptrace.ResourceSpans) bool {
		if walkErr != nil {
			return false
		}
		id := piiProjectID(rs)
		switch actions[id] {
		case piiUnresolved:
			n := int64(piiSpanCount(rs))
			out.rejectedSpans += n
			out.project(id).dropped += n
			return true
		case piiRedact:
			c := caches[id]
			if c == nil {
				c = piiscrub.NewCache()
				caches[id] = c
			}
			st, err := walk(rs, c)
			if err != nil {
				walkErr = err
				return false
			}
			d := out.project(id)
			d.scrubbed += int64(st.Spans)
			d.unscannable += int64(st.Unscannable)
		}
		return false
	})
	if walkErr != nil {
		// The error's text is not logged: it could quote a value.
		s.recordPIIWalkFailure()
		s.log.Error("PII scrub failed; request refused as retryable",
			"event", "pii_scrub_failed", "cause", "error")
		return piiOutcome{}, rejectPIIScrub
	}
	return out, nil
}

// piiReadings reads the settings of ids.
func (s *Server) piiReadings(ctx context.Context, ck string, result *auth.ResolveResult, ids []string) map[string]auth.PIIReading {
	if s.pii.settings != nil {
		return s.pii.settings(ctx, ck, result, ids)
	}
	return s.auth.ProjectPIIRedactions(ctx, ck, result, ids)
}

// piiProjectID is the project a resource was stamped with, "" when none.
func piiProjectID(rs ptrace.ResourceSpans) string {
	v, ok := rs.Resource().Attributes().Get(piiProjectIDAttr)
	if !ok {
		return ""
	}
	return v.AsString()
}

// piiProjectIDs are the distinct projects of td's resources, sorted.
func piiProjectIDs(td ptrace.Traces) []string {
	seen := make(map[string]struct{})
	resources := td.ResourceSpans()
	for i := 0; i < resources.Len(); i++ {
		seen[piiProjectID(resources.At(i))] = struct{}{}
	}
	ids := make([]string, 0, len(seen))
	for id := range seen {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}

func piiSpanCount(rs ptrace.ResourceSpans) int {
	n := 0
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		n += scopes.At(i).Spans().Len()
	}
	return n
}

// addPIIPartialSuccess adds the spans the scrub removed to an export
// response's partial success, after any other rejected spans.
func addPIIPartialSuccess(resp ptraceotlp.ExportResponse, rejected int64) {
	if rejected <= 0 {
		return
	}
	partial := resp.PartialSuccess()
	partial.SetRejectedSpans(partial.RejectedSpans() + rejected)
	msg := piiPartialMessage
	if prev := partial.ErrorMessage(); prev != "" {
		msg = prev + "; " + msg
	}
	partial.SetErrorMessage(msg)
}

// PIIScrubStats is the pii_scrub section of /healthz (in ingest): the mode in
// force and, per project id, what the scrub did since the process started.
// No value is ever reported.
type PIIScrubStats struct {
	Mode     string `json:"mode"`
	ForceAll bool   `json:"force_all"`
	// WalkFailures counts requests refused because the scrub panicked or
	// failed.
	WalkFailures int64                           `json:"walk_failures"`
	Projects     map[string]PIIScrubProjectStats `json:"projects"`
}

// PIIScrubProjectStats are one project's PII scrub counters.
type PIIScrubProjectStats struct {
	// ScrubbedSpans: spans walked because redaction was on.
	ScrubbedSpans int64 `json:"scrubbed_spans"`
	// DroppedSpans: spans not stored because the setting could not be read
	// and other projects of the request could be stored.
	DroppedSpans int64 `json:"dropped_spans"`
	// UnscannableValues: values replaced with the could-not-be-scanned text.
	UnscannableValues int64 `json:"unscannable_values"`
	// Refusals: requests refused as retryable because no project of them
	// had a setting that could be used.
	Refusals int64 `json:"refusals"`
	// Unresolved counts, by reading state, the requests in which this
	// project's setting could not be used.
	Unresolved map[string]int64 `json:"unresolved,omitempty"`
}

type piiStats struct {
	mu           sync.Mutex
	walkFailures int64
	projects     map[string]*PIIScrubProjectStats
}

// projectLocked returns id's counters, creating them; mu must be held.
func (p *piiStats) projectLocked(id string) *PIIScrubProjectStats {
	if id == "" {
		id = piiNoProject
	}
	if c := p.projects[id]; c != nil {
		return c
	}
	if p.projects == nil {
		p.projects = make(map[string]*PIIScrubProjectStats)
	}
	if len(p.projects) >= piiMaxProjectStats {
		id = piiOtherProjects
		if c := p.projects[id]; c != nil {
			return c
		}
	}
	c := &PIIScrubProjectStats{}
	p.projects[id] = c
	return c
}

func (c *PIIScrubProjectStats) addUnresolved(state string) {
	if state == "" {
		return
	}
	if c.Unresolved == nil {
		c.Unresolved = make(map[string]int64)
	}
	c.Unresolved[state]++
}

// recordPIIOutcome records a request whose preparation succeeded.
func (s *Server) recordPIIOutcome(o piiOutcome) {
	if len(o.projects) == 0 {
		return
	}
	s.pii.stats.mu.Lock()
	defer s.pii.stats.mu.Unlock()
	for id, d := range o.projects {
		c := s.pii.stats.projectLocked(id)
		c.ScrubbedSpans += d.scrubbed
		c.DroppedSpans += d.dropped
		c.UnscannableValues += d.unscannable
		c.addUnresolved(d.unresolved)
	}
}

// recordPIIRefusal records a request refused because every project's setting
// was unresolved; states maps each project to its reading's state.
func (s *Server) recordPIIRefusal(states map[string]string) {
	s.pii.stats.mu.Lock()
	defer s.pii.stats.mu.Unlock()
	for id, state := range states {
		c := s.pii.stats.projectLocked(id)
		c.Refusals++
		c.addUnresolved(state)
	}
}

func (s *Server) recordPIIWalkFailure() {
	s.pii.stats.mu.Lock()
	s.pii.stats.walkFailures++
	s.pii.stats.mu.Unlock()
}

// PIIScrubStats reports the PII scrub mode and counters.
func (s *Server) PIIScrubStats() PIIScrubStats {
	s.pii.stats.mu.Lock()
	defer s.pii.stats.mu.Unlock()
	out := PIIScrubStats{
		Mode:         s.pii.cfg.Mode.String(),
		ForceAll:     s.pii.cfg.ForceAll,
		WalkFailures: s.pii.stats.walkFailures,
		Projects:     make(map[string]PIIScrubProjectStats, len(s.pii.stats.projects)),
	}
	for id, c := range s.pii.stats.projects {
		cp := *c
		if c.Unresolved != nil {
			cp.Unresolved = make(map[string]int64, len(c.Unresolved))
			for k, v := range c.Unresolved {
				cp.Unresolved[k] = v
			}
		}
		out.Projects[id] = cp
	}
	return out
}
