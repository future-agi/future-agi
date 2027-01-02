package server

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// PIIScrubMode is FI_PII_SCRUB.
type PIIScrubMode uint8

const (
	// PIIScrubOff is the default of a Server built without WithPIIScrub.
	PIIScrubOff PIIScrubMode = iota
	// PIIScrubEnforce applies the authenticated project's settings.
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

// ParsePIIScrubMode parses FI_PII_SCRUB. An unset variable means enforce;
// an unrecognised value is an error, never off.
func ParsePIIScrubMode(v string) (PIIScrubMode, error) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "enforce":
		return PIIScrubEnforce, nil
	case "off":
		return PIIScrubOff, nil
	}
	return PIIScrubEnforce, errors.New("FI_PII_SCRUB must be off or enforce")
}

// ParsePIIPhoneMatcher parses FI_PII_PHONE_MATCHER. An unset variable means
// superset, the matcher that masks every phone shape; parity, which follows
// the Python scrubber and so masks less, must be named. An unrecognised value
// is an error, never parity.
func ParsePIIPhoneMatcher(v string) (piiscrub.PhoneMatcher, error) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "superset":
		return piiscrub.PhoneSuperset, nil
	case "parity":
		return piiscrub.PhoneParity, nil
	}
	return piiscrub.PhoneSuperset, errors.New("FI_PII_PHONE_MATCHER must be superset or parity")
}

// PIIScrubConfig controls redaction for authenticated requests. The zero
// PhoneMatcher is the superset.
type PIIScrubConfig struct {
	Mode         PIIScrubMode
	IDKeys       piiscrub.IDTokenKeySource // optional; missing keys produce plain entity tokens
	PhoneMatcher piiscrub.PhoneMatcher
}

// ErrIDTokenSecretRequired is the fixed startup refusal for a deployment that
// requires signed ID tokens. It names the settings, never a value.
var ErrIDTokenSecretRequired = errors.New("ID_TOKEN_SECRET is empty but FI_REQUIRE_ID_TOKEN_SECRET=true; the collector will not start without it")

// parseRequireIDTokenSecret reads FI_REQUIRE_ID_TOKEN_SECRET. Unset means
// false, so self-hosted collectors keep plain tokens. An unrecognised value
// is an error, never false.
func parseRequireIDTokenSecret(v string) (bool, error) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "false":
		return false, nil
	case "true":
		return true, nil
	}
	return false, errors.New("FI_REQUIRE_ID_TOKEN_SECRET must be true or false")
}

// StartupPIIScrubOption reads the scrub settings and logs the effective mode.
// An empty ID_TOKEN_SECRET selects plain tokens with one warning, unless
// FI_REQUIRE_ID_TOKEN_SECRET=true, which makes it a startup error.
func StartupPIIScrubOption(log *slog.Logger, authEnabled bool, getenv func(string) string) (Option, error) {
	mode, err := ParsePIIScrubMode(getenv("FI_PII_SCRUB"))
	if err != nil {
		return Option{}, err
	}
	phone, err := ParsePIIPhoneMatcher(getenv("FI_PII_PHONE_MATCHER"))
	if err != nil {
		return Option{}, err
	}
	require, err := parseRequireIDTokenSecret(getenv("FI_REQUIRE_ID_TOKEN_SECRET"))
	if err != nil {
		return Option{}, err
	}
	cfg := PIIScrubConfig{
		Mode:         mode,
		IDKeys:       piiscrub.NewIDTokenKeySource(getenv("ID_TOKEN_SECRET")),
		PhoneMatcher: phone,
	}
	if cfg.IDKeys == nil {
		if require {
			return Option{}, ErrIDTokenSecretRequired
		}
		log.Warn("ID_TOKEN_SECRET is empty; ID redaction uses plain entity tokens")
	}
	switch {
	case !authEnabled:
		cfg.Mode = PIIScrubOff
		log.Warn("PII scrub is off (authentication disabled)", "pii_scrub", cfg.Mode.String())
	case cfg.Mode == PIIScrubOff:
		log.Warn("PII scrub is off (FI_PII_SCRUB=off): span content is stored as sent for every project",
			"pii_scrub", cfg.Mode.String())
	case cfg.PhoneMatcher == piiscrub.PhoneParity:
		// Parity follows the Python scrubber, so a number its metadata or
		// rules reject stays unmasked. Make the choice visible.
		log.Warn("PII scrub phone matcher is parity (FI_PII_PHONE_MATCHER=parity): phone numbers the Python scrubber would not mask are stored as sent",
			"pii_scrub", cfg.Mode.String(), "pii_phone_matcher", cfg.PhoneMatcher.String())
	default:
		log.Info("PII scrub", "pii_scrub", cfg.Mode.String(), "pii_phone_matcher", cfg.PhoneMatcher.String())
	}
	return WithPIIScrub(cfg), nil
}

// WithPIIScrub sets the server's PII scrub configuration.
func WithPIIScrub(cfg PIIScrubConfig) Option { return Option{piiScrub: &cfg} }

const (
	piiMaxProjectStats = 4096
	piiOtherProjects   = "other"
	piiNoProject       = "none"
	piiProjectIDAttr   = "fi.project_id"
	piiPartialMessage  = "spans rejected: the PII redaction setting of their project could not be read, or the project no longer exists; nothing of them was stored"
	piiWorkLimitNotice = "some values were stored as unscannable because the request exceeded the redaction work limit"
)

const piiSettingsRetrySeconds = 5

var (
	rejectPIIUnresolved = &rejection{reason: "pii_settings", kind: rejectBusy, retryAfter: strconv.Itoa(piiSettingsRetrySeconds),
		msg: "project PII redaction settings temporarily unavailable, retry later"}
	rejectPIIScrub = &rejection{reason: "pii_scrub", kind: rejectBusy, retryAfter: "5",
		msg: "content redaction temporarily unavailable, retry later"}
)

type piiScrubber struct {
	cfg      PIIScrubConfig
	settings func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading
	walk     func(ptrace.ResourceSpans, *piiscrub.Cache) (piiscrub.ResourceStats, error)
	stats    piiStats
}

type piiAction uint8

const (
	piiRedact piiAction = iota // A missing map entry must not pass content as sent.
	piiSkip
	piiGracePass
	piiStaleRedact
	piiUnresolved
	piiDeleted
	piiRestart
)

func piiActionFor(r auth.PIIReading, raceLimit, grace time.Duration) piiAction {
	if r.State == auth.PIIOutOfScope {
		return piiRestart // There is no authorised reading for this generation.
	}
	if r.Enabled {
		return piiRedact
	}
	switch r.State {
	case auth.PIIFresh:
		return piiSkip
	case auth.PIIStale:
		if r.Age >= 0 && r.Age < raceLimit {
			return piiSkip
		}
		return piiStaleRedact
	case auth.PIIRefreshFailed:
		if r.Age >= 0 && r.Age <= grace {
			return piiGracePass
		}
		return piiStaleRedact
	case auth.PIINeverRead:
		if r.Deleted {
			return piiDeleted
		}
		return piiUnresolved
	default:
		return piiRedact
	}
}

// piiOutcome travels with the prepared attempt. Only an accepted request may
// publish its deltas. Dropped spans are reported through OTLP partial success.
type piiOutcome struct {
	rejectedSpans int64
	projects      map[string]*PIIScrubProjectStats
	// saved, when set, receives the pricing names of the walked spans before
	// the walk. It belongs to the request, not to this attempt.
	saved *pricingname.SavedNames
	// hideIO holds the redacting projects whose mode is hide_io.
	hideIO map[string]bool
}

func (o *piiOutcome) project(id string) *PIIScrubProjectStats {
	if o.projects == nil {
		o.projects = make(map[string]*PIIScrubProjectStats)
	}
	if o.projects[id] == nil {
		o.projects[id] = &PIIScrubProjectStats{}
	}
	return o.projects[id]
}

// scrubPII runs after routing and stamping, before the final price. A panic or
// error in the walk refuses the entire attempt; none of its pdata may be used.
func (s *Server) scrubPII(ctx context.Context, ck string, result *auth.ResolveResult, td ptrace.Traces) (out piiOutcome, err error) {
	if s.pii.cfg.Mode != PIIScrubEnforce || result == nil || td.ResourceSpans().Len() == 0 {
		return piiOutcome{}, nil
	}
	defer func() {
		if recover() != nil {
			s.recordPIIWalkFailure()
			out, err = piiOutcome{}, rejectPIIScrub
		}
	}()

	// A group with no spans produces no rows. Discard it before collecting
	// project IDs so its metadata needs neither a scan nor a project share.
	resources := td.ResourceSpans()
	resources.RemoveIf(func(rs ptrace.ResourceSpans) bool { return piiSpanCount(rs) == 0 })
	if resources.Len() == 0 {
		return piiOutcome{}, nil
	}
	ids := piiProjectIDs(td)
	settings := s.pii.settings
	if settings == nil {
		settings = s.auth.ProjectPIIRedactions
	}
	readings := settings(ctx, ck, result, ids)
	if err := ctx.Err(); err != nil {
		// A caller that stopped waiting is not a settings refusal.
		return piiOutcome{}, err
	}
	raceLimit, grace := s.auth.PIIReadLimits()
	actions := make(map[string]piiAction, len(ids))
	var unresolved, deleted int
	var walk bool
	for _, id := range ids {
		action := piiActionFor(readings[id], raceLimit, grace)
		actions[id] = action
		switch action {
		case piiRestart:
			return piiOutcome{}, &auth.ProjectAuthChangedError{}
		case piiUnresolved:
			unresolved++
			walk = true
		case piiStaleRedact:
			out.project(id).StaleRedacts++
			walk = true
		case piiDeleted:
			deleted++
			walk = true
		case piiRedact:
			walk = true
			if readings[id].HideIO {
				if out.hideIO == nil {
					out.hideIO = make(map[string]bool)
				}
				out.hideIO[id] = true
			}
		case piiGracePass:
			out.project(id).GracePasses++
		}
	}
	// A deleted project has nothing to accept. Do not turn a transient
	// failure into a permanent partial rejection solely on its account.
	if unresolved > 0 && unresolved+deleted == len(ids) {
		s.recordPIIRefusal(actions)
		return piiOutcome{}, rejectPIIUnresolved
	}
	if walk {
		out.saved = pricingname.SavedNamesFrom(ctx)
		err = s.applyPII(td, actions, &out)
		out.saved = nil // conversion reads the record from the context
		if err != nil {
			s.recordPIIWalkFailure()
			return piiOutcome{}, rejectPIIScrub
		}
	}
	return out, nil
}

func (s *Server) applyPII(td ptrace.Traces, actions map[string]piiAction, out *piiOutcome) error {
	walk := s.pii.walk
	if walk == nil {
		walk = piiscrub.ScrubResourceSpansWithStats
	}
	// Only distinct projects whose content will be scanned need a share.
	// Several ResourceSpans for one project reuse both its cache and its share.
	redacting := 0
	for _, action := range actions {
		if action == piiRedact || action == piiStaleRedact {
			redacting++
		}
	}
	// Read every project ID before any walk can change resource attributes,
	// and count each scanned project's groups so that its unspent reserve can
	// return to the shared pool after its last one.
	resources := td.ResourceSpans()
	ids := make([]string, resources.Len())
	var order []int
	groups := make(map[string]int, redacting)
	first := make(map[string]int, redacting)
	for i := range ids {
		id := piiProjectID(resources.At(i))
		ids[i] = id
		switch actions[id] {
		case piiSkip, piiGracePass, piiDeleted, piiUnresolved:
			continue
		}
		if groups[id] == 0 {
			first[id] = i
		}
		groups[id]++
		order = append(order, i)
	}
	// Save the names pricing reads from every span about to be walked, before
	// any of them is scrubbed (pricingname.SavedNames).
	if out.saved != nil && len(order) > 0 {
		projects := make([]string, len(order))
		walked := make([]ptrace.ResourceSpans, len(order))
		for k, i := range order {
			projects[k], walked[k] = ids[i], resources.At(i)
		}
		out.saved.Save(projects, walked)
	}
	// Scan projects with less text to scan first, so each returns its unspent
	// reserve before a larger one needs it. A text repeated within a project
	// counts once, as its shared cache scans it once. Ties keep request
	// order, and a project's groups stay together in request order. The
	// estimate only approximates candidate work; every project keeps its
	// reserve whatever its place in the order.
	if len(first) > 1 {
		demand := make(map[string]int, len(first))
		estimates := make(map[string]*piiscrub.ProjectDemand, len(first))
		for _, i := range order {
			id := ids[i]
			e := estimates[id]
			if e == nil {
				e = new(piiscrub.ProjectDemand)
				estimates[id] = e
			}
			demand[id] += e.Add(resources.At(i))
		}
		clear(estimates) // release the recorded texts before the walk
		sort.SliceStable(order, func(a, b int) bool {
			x, y := ids[order[a]], ids[order[b]]
			if demand[x] != demand[y] {
				return demand[x] < demand[y]
			}
			return first[x] < first[y]
		})
	}
	budget := piiscrub.NewRequestBudget(redacting)
	caches := make(map[string]*piiscrub.Cache, redacting)
	for _, i := range order {
		id := ids[i]
		c := caches[id]
		if c == nil {
			c = piiscrub.NewProjectCacheWithPhoneMatcher(budget, id, s.pii.cfg.IDKeys, s.pii.cfg.PhoneMatcher)
			if out.hideIO[id] {
				c.HideIO()
			}
			caches[id] = c
		}
		st, err := walk(resources.At(i), c)
		if err != nil {
			return rejectPIIScrub
		}
		d := out.project(id)
		d.DroppedMetadata += int64(st.DroppedMetadata)
		d.DroppedIdentities += int64(st.DroppedIdentities)
		d.ScrubbedSpans += int64(st.Spans)
		d.UnscannableValues += int64(st.Unscannable)
		if groups[id]--; groups[id] == 0 {
			c.Done()
		}
	}
	next := 0
	resources.RemoveIf(func(rs ptrace.ResourceSpans) bool {
		id := ids[next]
		next++
		switch actions[id] {
		case piiDeleted, piiUnresolved:
			n := int64(piiSpanCount(rs))
			out.rejectedSpans += n
			out.project(id).DroppedSpans += n
			return true
		}
		return false
	})
	// Cache counts are cumulative across this project's resource groups.
	for id, c := range caches {
		d := out.project(id)
		d.BudgetMasks = int64(c.MaskedByBudget())
		d.ValueCapMasks = int64(c.MaskedByCap())
	}
	return nil
}

func piiProjectID(rs ptrace.ResourceSpans) string {
	v, ok := rs.Resource().Attributes().Get(piiProjectIDAttr)
	if !ok {
		return ""
	}
	return v.Str()
}

func piiProjectIDs(td ptrace.Traces) []string {
	seen := make(map[string]struct{})
	var ids []string
	resources := td.ResourceSpans()
	for i := 0; i < resources.Len(); i++ {
		id := piiProjectID(resources.At(i))
		if _, exists := seen[id]; !exists {
			ids = append(ids, id)
			seen[id] = struct{}{}
		}
	}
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

// PIIScrubStats is a constant-size snapshot for the health and metrics probes.
type PIIScrubStats struct {
	PIIScrubProjectStats
	Mode              string `json:"mode"`
	WalkFailures      int64  `json:"walk_failures"`
	NeverReadRefusals int64  `json:"never_read_refusals"`
}

// PIIScrubProjectStats counts spans, values, project decisions and refusals.
// BudgetMasks and ValueCapMasks are disjoint subsets of UnscannableValues.
type PIIScrubProjectStats struct {
	ScrubbedSpans     int64 `json:"scrubbed_spans"`
	DroppedSpans      int64 `json:"dropped_spans"`
	DroppedMetadata   int64 `json:"dropped_metadata"`
	DroppedIdentities int64 `json:"dropped_identities"`
	UnscannableValues int64 `json:"unscannable_values"`
	BudgetMasks       int64 `json:"budget_masks"`
	ValueCapMasks     int64 `json:"value_cap_masks"`
	StaleRedacts      int64 `json:"stale_redacts"`
	GracePasses       int64 `json:"grace_passes"`
	Refusals          int64 `json:"refusals"`
}

func (p *PIIScrubProjectStats) add(d *PIIScrubProjectStats) {
	p.ScrubbedSpans += d.ScrubbedSpans
	p.DroppedSpans += d.DroppedSpans
	p.DroppedMetadata += d.DroppedMetadata
	p.DroppedIdentities += d.DroppedIdentities
	p.UnscannableValues += d.UnscannableValues
	p.BudgetMasks += d.BudgetMasks
	p.ValueCapMasks += d.ValueCapMasks
	p.StaleRedacts += d.StaleRedacts
	p.GracePasses += d.GracePasses
}

type piiStats struct {
	mu       sync.Mutex
	totals   PIIScrubStats
	projects map[string]*PIIScrubProjectStats
}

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
	if len(p.projects) >= piiMaxProjectStats-1 {
		id = piiOtherProjects
	}
	if p.projects[id] == nil {
		p.projects[id] = &PIIScrubProjectStats{}
	}
	return p.projects[id]
}

// recordPIIOutcome publishes a final accepted attempt, including permanent
// drops when no resources remain to enqueue. It reports whether to warn the
// sender about work-limit masks; log sampling never suppresses the response.
func (s *Server) recordPIIOutcome(o piiOutcome) bool {
	if len(o.projects) == 0 {
		return false
	}
	var budget, valueCap, droppedMetadata int64
	p := &s.pii.stats
	p.mu.Lock()
	for id, d := range o.projects {
		p.projectLocked(id).add(d)
		p.totals.add(d)
		budget += d.BudgetMasks
		valueCap += d.ValueCapMasks
		droppedMetadata += d.DroppedMetadata
	}
	p.mu.Unlock()
	const dropEvent = "pii_metadata_name_limit"
	if droppedMetadata > 0 && s.log != nil && s.refusalLog.Allow(dropEvent, time.Now()) {
		s.log.Warn("omitted metadata entries from large attribute maps", "event", dropEvent, "dropped_entries", droppedMetadata)
	}
	if budget == 0 && valueCap == 0 {
		return false
	}
	const event = "pii_redaction_work_limit"
	if s.log != nil && s.refusalLog.Allow(event, time.Now()) {
		s.log.Warn(piiWorkLimitNotice, "event", event, "budget_masks", budget, "value_cap_masks", valueCap)
	}
	return true
}

func (s *Server) recordPIIRefusal(actions map[string]piiAction) {
	p := &s.pii.stats
	p.mu.Lock()
	defer p.mu.Unlock()
	p.totals.Refusals++
	p.totals.NeverReadRefusals++
	for id, action := range actions {
		if action == piiUnresolved {
			p.projectLocked(id).Refusals++
		}
	}
}

func (s *Server) recordPIIWalkFailure() {
	p := &s.pii.stats
	p.mu.Lock()
	p.totals.WalkFailures++
	p.totals.Refusals++
	p.mu.Unlock()
	s.log.Error("PII scrub failed; request refused as retryable", "event", "pii_scrub_failed")
}

// PIIScrubStats reports totals without copying the per-project map.
func (s *Server) PIIScrubStats() PIIScrubStats {
	p := &s.pii.stats
	p.mu.Lock()
	defer p.mu.Unlock()
	out := p.totals
	out.Mode = s.pii.cfg.Mode.String()
	return out
}

// PIIScrubMetrics snapshots the totals and the bounded project buckets at
// the same instant. The metrics handler can format them after unlocking.
func (s *Server) PIIScrubMetrics() (PIIScrubStats, map[string]PIIScrubProjectStats) {
	p := &s.pii.stats
	p.mu.Lock()
	defer p.mu.Unlock()
	totals := p.totals
	totals.Mode = s.pii.cfg.Mode.String()
	projects := make(map[string]PIIScrubProjectStats, len(p.projects))
	for id, stats := range p.projects {
		projects[id] = *stats
	}
	return totals, projects
}

// PIIScrubProjectStats reports a single project or the overflow bucket.
// Looking up an untracked project does not allocate a counter.
func (s *Server) PIIScrubProjectStats(id string) PIIScrubProjectStats {
	p := &s.pii.stats
	p.mu.Lock()
	defer p.mu.Unlock()
	if c := p.projects[id]; c != nil {
		return *c
	}
	return PIIScrubProjectStats{}
}
