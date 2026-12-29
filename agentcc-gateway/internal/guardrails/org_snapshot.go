package guardrails

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgSnapshot is an org's config together with every org check built from
// it, published under one revision and never changed afterwards.
//
// A reload builds the whole snapshot before publishing it, so no request can
// see a new config with a check built from an older one, or the reverse. A
// request takes one snapshot on first use and keeps it for its whole life
// (models.RequestContext.GuardrailSnapshot). A build that fails publishes
// nothing, and a build that finishes after a newer revision was published is
// discarded.
//
// A snapshot records the store's hash of the config it was built from
// (Store.GetWithHash). A published snapshot whose hash is no longer
// the store's is older than the config; the comment above rebuildFirstDelay
// says how long it can keep serving.
//
// Key policies are pinned separately from org checks. A failed org-check build
// can therefore leave the previous org checks serving while a new request uses
// the current key policies. Their checker instances stay in the dynamic cache,
// whose keys include a hash of each check's config.
type orgSnapshot struct {
	owner      *GuardrailPlugin // the plugin that built it
	orgID      string
	revision   uint64
	config     *tenant.OrgConfig    // nil when the org has no config
	configHash [32]byte             // the store's hash of config
	hasConfig  bool                 // whether the store held a config for the org
	incomplete bool                 // unavailable stand-ins stay local to this context
	builtAt    time.Time            // when the build started
	checks     map[string]Guardrail // enabled org checks by name; nil value = no implementation
}

// requestSnapshots is local to a RequestContext. Only the immutable revision
// behind a required inspection crosses from HTTP preflight to the handler.
type requestSnapshots struct {
	mu         sync.Mutex
	owner      *GuardrailPlugin
	snaps      []*orgSnapshot
	keyConfigs map[string]*tenant.GuardrailConfig
	keyBehind  map[string]bool
}

// inspectionSnapshot carries the org snapshot and the key-policy config that
// declaration-only inspection selected with it across the preflight boundary.
type inspectionSnapshot struct {
	snap      *orgSnapshot
	keyConfig *tenant.GuardrailConfig
}

func (r *requestSnapshots) get(orgID string) *orgSnapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, s := range r.snaps {
		if s.orgID == orgID {
			return s
		}
	}
	return nil
}

func (r *requestSnapshots) put(snap *orgSnapshot) *orgSnapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, s := range r.snaps {
		if s.orgID == snap.orgID {
			return s
		}
	}
	r.snaps = append(r.snaps, snap)
	return snap
}

func (r *requestSnapshots) keyConfig(orgID string) (*tenant.GuardrailConfig, bool, bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	cfg, ok := r.keyConfigs[orgID]
	return cfg, ok, r.keyBehind[orgID]
}

func (r *requestSnapshots) putKeyConfig(orgID string, cfg *tenant.GuardrailConfig, behind bool) *tenant.GuardrailConfig {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.keyConfigs == nil {
		r.keyConfigs = make(map[string]*tenant.GuardrailConfig)
	}
	if r.keyBehind == nil {
		r.keyBehind = make(map[string]bool)
	}
	if existing, ok := r.keyConfigs[orgID]; ok {
		return existing
	}
	r.keyConfigs[orgID] = cfg
	r.keyBehind[orgID] = behind
	return cfg
}

// HasNoKeyPolicy answers for models.RequestContext.KeyHasNoPolicy: whether the request
// holds a complete snapshot of orgID in which no policy names keyID.
func (r *requestSnapshots) HasNoKeyPolicy(orgID, keyID string) bool {
	snap := r.get(orgID)
	if snap == nil {
		return false
	}
	cfg, pinned, _ := r.keyConfig(orgID)
	if !pinned {
		if snap.incomplete || r.owner == nil || r.owner.tenantStore == nil || r.owner.behindStore(snap) {
			return false
		}
		cfg = snap.guardrailConfig()
	}
	return len(cfg.KeyPoliciesFor(keyID)) == 0
}

// pinRequiredSnapshot keeps a pending inspection on the revision that
// declared it. Otherwise the handler takes its own snapshot after reading
// the body, including any configuration published during that read.
func (p *GuardrailPlugin) pinRequiredSnapshot(rc *models.RequestContext, orgID string) {
	if !rc.Inspection.Required(models.InspectionInput) && !rc.Inspection.Required(models.InspectionOutput) {
		return
	}
	held, _ := rc.GuardrailSnapshot.(*requestSnapshots)
	if held == nil || held.owner != p {
		return
	}
	if snap := held.get(orgID); snap != nil && !snap.incomplete {
		cfg, ok, _ := held.keyConfig(orgID)
		if !ok {
			cfg = snap.guardrailConfig()
		}
		rc.Inspection.SetGuardrailSnapshot(&inspectionSnapshot{snap: snap, keyConfig: cfg})
	}
}

// How long a snapshot older than its org's config can keep serving.
//
// A published snapshot is older than the config when the store's hash for
// the org is not the one it was built from: a build of the new config failed,
// or a change reached the store without the change callback. Requests are
// never held up by this: each one is served the published snapshot, counted
// in agentcc_guardrail_snapshot_stale_total, and starts the org's background
// rebuild worker (rebuildBehind) if none is running. One worker runs per org.
//
// The worker waits rebuildFirstDelay (1s) before its first build, so a change
// whose callback is already building it is not built twice, and doubles the
// wait after each failed build up to rebuildMaxDelay (1 minute): 1s, 2s, 4s,
// 8s, 16s, 32s, 60s, 60s. It stops as soon as a build is published or the
// published snapshot matches the config again. It gives up after
// rebuildAttempts (8) failed builds of the same config, about 3 minutes
// after it started; a config change during the round restarts the count.
// Once a round has given up, the next request served from the older
// snapshot starts a new round, but no sooner than rebuildMaxDelay after the
// last round ended.
//
// So while the org has traffic, a failing build is retried at least once
// every rebuildMaxDelay plus rebuildFirstDelay, and an older snapshot keeps
// serving at most about 61 seconds after a build of the current config can
// succeed. Each round logs one warning with the org id, the serving revision
// and the snapshot's age (time since its build started); each failed build
// logs an error and counts in agentcc_guardrail_snapshot_build_failures_total.
// None of these name config values.
const (
	rebuildFirstDelay = time.Second
	rebuildMaxDelay   = time.Minute
	rebuildAttempts   = 8
)

// Counters in the gateway's metrics registry (metrics.Registry, rendered on
// the Prometheus endpoint). Neither carries the org id as a label.
const (
	staleSnapshotMetric = "agentcc_guardrail_snapshot_stale_total"
	staleSnapshotHelp   = "Requests served an org guardrail snapshot older than the org config"
	buildFailureMetric  = "agentcc_guardrail_snapshot_build_failures_total"
	buildFailureHelp    = "Org guardrail snapshot builds that failed; the previous revision kept serving"
)

// orgConfig returns the config the snapshot was built from, or nil.
func (s *orgSnapshot) orgConfig() *tenant.OrgConfig {
	if s == nil {
		return nil
	}
	return s.config
}

// guardrailConfig returns the snapshot's guardrail settings, or nil.
func (s *orgSnapshot) guardrailConfig() *tenant.GuardrailConfig {
	if cfg := s.orgConfig(); cfg != nil {
		return cfg.Guardrails
	}
	return nil
}

// orgSlot holds an org's published snapshot.
type orgSlot struct {
	current atomic.Pointer[orgSnapshot]

	// failedBuild is the snapshot of the newest finished build if that build
	// failed, or nil. It is never served; failedFor reads its config hash.
	failedBuild atomic.Pointer[orgSnapshot]

	// building is the revision of the newest build under way, or 0.
	building atomic.Uint64

	// rebuilding is set while a background worker owns the org's rebuilds.
	rebuilding atomic.Bool
	// roundEnded is when the last background round gave up (Unix ns), or 0.
	roundEnded atomic.Int64
}

// failedFor reports whether the org's newest build failed and was of the
// store config with this hash. It is false while any build is under way, and
// for a config no build has tried yet: both are pending, not failed.
func (s *orgSlot) failedFor(hash [32]byte, hasConfig bool) bool {
	failed := s.failedBuild.Load()
	return failed != nil && s.building.Load() == 0 &&
		failed.hasConfig == hasConfig && failed.configHash == hash
}

// finishBuild records the end of the build of revision: failed is its
// snapshot if it failed, or nil if it was published. A build that is no
// longer the newest records nothing. Builds start under the same lock, so
// one that starts now cannot have its own result overwritten by this one.
func (p *GuardrailPlugin) finishBuild(slot *orgSlot, revision uint64, failed *orgSnapshot) {
	p.snapshotMu.Lock()
	defer p.snapshotMu.Unlock()
	if slot.building.CompareAndSwap(revision, 0) {
		slot.failedBuild.Store(failed)
	}
}

// ReloadOrg builds every org check of the org's current config into a new
// snapshot and publishes it under a new revision in one swap. If any check
// fails to build, nothing is published: the previous snapshot keeps serving
// under its own revision, the error is returned and logged, and the build is
// retried in the background (rebuildBehind). The error names the checks
// only, never their config.
func (p *GuardrailPlugin) ReloadOrg(orgID string) error {
	if p.tenantStore == nil || orgID == "" {
		return nil
	}
	_, err := p.reloadOrg(orgID, true)
	return err
}

// reloadOrg builds the org's snapshot and publishes it if the build is
// complete and no newer revision is already published. It returns the
// snapshot it built, published or not. With create false, an org that no
// request has used yet is left alone: its first request builds from the
// config current at that time.
func (p *GuardrailPlugin) reloadOrg(orgID string, create bool) (*orgSnapshot, error) {
	return p.reloadSlot(orgID, create, nil)
}

// errSlotReplaced reports that a background worker's slot is no longer its
// org's: the org was deleted, and its slot dropped, while the worker slept.
var errSlotReplaced = errors.New("guardrail snapshot slot is no longer the org's")

// reloadSlot does reloadOrg's work. With owned set (a background worker's
// slot), it rebuilds only that slot: if owned is no longer the org's slot
// when the revision would be taken, it builds nothing, and if it stops being
// the org's slot during the build, it publishes nothing. Either way it
// returns errSlotReplaced, and the org's current slot, if any, is left to its
// own requests and worker.
func (p *GuardrailPlugin) reloadSlot(orgID string, create bool, owned *orgSlot) (*orgSnapshot, error) {
	// The revision is taken and the config read under one lock, so a higher
	// revision always holds a config read no earlier than a lower one.
	p.snapshotMu.Lock()
	slot := p.orgSlots[orgID]
	if owned != nil && slot != owned {
		p.snapshotMu.Unlock()
		return nil, errSlotReplaced
	}
	if slot == nil {
		if !create {
			p.snapshotMu.Unlock()
			return nil, nil
		}
		if p.orgSlots == nil {
			p.orgSlots = make(map[string]*orgSlot)
		}
		slot = &orgSlot{}
		p.orgSlots[orgID] = slot
	}
	p.lastRevision++
	revision := p.lastRevision
	slot.building.Store(revision)
	cfg, hash, hasConfig := p.tenantStore.GetWithHash(orgID)
	p.snapshotMu.Unlock()

	built, err := p.buildOrgSnapshot(orgID, revision, cfg, hash, hasConfig)
	if err != nil {
		p.finishBuild(slot, revision, built)
		var serving uint64
		if cur := slot.current.Load(); cur != nil {
			serving = cur.revision
		}
		slog.Error("guardrail config reload failed, previous revision kept",
			"org_id", orgID,
			"revision", revision,
			"serving_revision", serving,
			"error", err,
		)
		p.countSnapshotEvent(buildFailureMetric, buildFailureHelp)
		// Retried in the background; nothing starts for an org with no
		// published snapshot, whose requests build their own.
		p.startRebuild(orgID, slot)
		return built, err
	}
	if owned != nil && p.slotFor(orgID) != owned {
		return built, errSlotReplaced
	}
	for {
		cur := slot.current.Load()
		if cur != nil && cur.revision > revision {
			// A newer config is already serving; this build is discarded.
			return built, nil
		}
		if slot.current.CompareAndSwap(cur, built) {
			p.finishBuild(slot, revision, nil)
			if !built.hasConfig {
				p.dropSlot(orgID, slot, built)
			}
			return built, nil
		}
	}
}

// dropSlot removes the slot of an org that no longer has a config, so a
// deleted or dropped org does not keep a slot for the plugin's lifetime. It
// removes only this slot, only while it still serves the empty snapshot just
// published and the store still has no config for the org. A build already
// under way for this slot then publishes into a slot no request finds, and an
// org that gets a config again gets a new slot on its first request.
func (p *GuardrailPlugin) dropSlot(orgID string, slot *orgSlot, published *orgSnapshot) {
	p.snapshotMu.Lock()
	defer p.snapshotMu.Unlock()
	if p.orgSlots[orgID] != slot || slot.current.Load() != published {
		return
	}
	if _, _, ok := p.tenantStore.GetWithHash(orgID); ok {
		return
	}
	delete(p.orgSlots, orgID)
}

// slotFor returns the org's slot, or nil if the org has none yet.
func (p *GuardrailPlugin) slotFor(orgID string) *orgSlot {
	p.snapshotMu.RLock()
	defer p.snapshotMu.RUnlock()
	return p.orgSlots[orgID]
}

// publishedOrgSnapshot returns the org's published snapshot, or nil.
func (p *GuardrailPlugin) publishedOrgSnapshot(orgID string) *orgSnapshot {
	if slot := p.slotFor(orgID); slot != nil {
		return slot.current.Load()
	}
	return nil
}

// orgSnapshotFor returns the snapshot rc uses for the org: the one it already
// holds, else the published one, which rc then keeps for the rest of its
// life. An org with a config but no snapshot yet has its first one built
// here; an org with no config gets an empty snapshot that is not published,
// so a config that arrives mid-request does not apply to its later stages.
// A request never waits for a rebuild: a config change is published by
// InvalidateDynamicCache, and until that finishes requests keep the previous
// revision. A published snapshot older than the store's config (a failed
// build, or a change that reached the store without the callback) still
// serves the request, which is counted and starts the org's background
// rebuild (rebuildBehind).
func (p *GuardrailPlugin) orgSnapshotFor(rc *models.RequestContext, orgID string) *orgSnapshot {
	if p.tenantStore == nil || orgID == "" {
		return nil
	}
	held, _ := rc.GuardrailSnapshot.(*requestSnapshots)
	if held != nil && held.owner == p {
		if s := held.get(orgID); s != nil {
			return s
		}
	} else {
		held = &requestSnapshots{owner: p}
	}
	var pinned *orgSnapshot
	var pinnedKeyConfig *tenant.GuardrailConfig
	var hasPinnedKeyConfig bool
	switch value := rc.Inspection.GuardrailSnapshot().(type) {
	case *inspectionSnapshot:
		if value != nil {
			pinned, pinnedKeyConfig, hasPinnedKeyConfig = value.snap, value.keyConfig, true
		}
	case *orgSnapshot:
		pinned = value
	}
	if pinned != nil && pinned.owner == p && pinned.orgID == orgID {
		rc.GuardrailSnapshot = held
		held.put(pinned)
		if hasPinnedKeyConfig {
			held.putKeyConfig(orgID, pinnedKeyConfig, false)
		}
		return pinned
	}
	slot := p.slotFor(orgID)
	var snap *orgSnapshot
	if slot != nil {
		snap = slot.current.Load()
	}
	if snap != nil {
		if p.behindStore(snap) {
			p.servedBehind(orgID, slot)
		}
	} else if cfg, hash, ok := p.tenantStore.GetWithHash(orgID); cfg == nil {
		snap = &orgSnapshot{owner: p, orgID: orgID, configHash: hash, hasConfig: ok}
	} else {
		built, _ := p.reloadOrg(orgID, true)
		if snap = p.publishedOrgSnapshot(orgID); snap == nil {
			// The first build failed, so there is no revision to fall back
			// to. Its failed checks are unavailable stand-ins; it serves this
			// request only and is never published.
			snap = built
		}
	}
	snap = held.put(snap)
	rc.GuardrailSnapshot = held
	return snap
}

// behindStore reports whether snap was built from a config other than the
// store's current one for its org. It compares the store's content hashes,
// so a sync that replaces a config with an equal copy is not a change.
func (p *GuardrailPlugin) behindStore(snap *orgSnapshot) bool {
	if snap == nil {
		return false
	}
	_, hash, ok := p.tenantStore.GetWithHash(snap.orgID)
	return ok != snap.hasConfig || hash != snap.configHash
}

// servedBehind records a request served from a snapshot older than its org's
// config and starts the background rebuild, unless the last round gave up
// less than the maximum retry delay ago.
func (p *GuardrailPlugin) servedBehind(orgID string, slot *orgSlot) {
	p.countSnapshotEvent(staleSnapshotMetric, staleSnapshotHelp)
	_, maxDelay, _ := p.rebuildSchedule()
	if ended := slot.roundEnded.Load(); ended != 0 && time.Since(time.Unix(0, ended)) < maxDelay {
		return
	}
	p.startRebuild(orgID, slot)
}

// startRebuild starts the org's background rebuild worker unless one is
// already running. It starts none for an org with no published snapshot (its
// requests build their own) or whose published snapshot is current.
func (p *GuardrailPlugin) startRebuild(orgID string, slot *orgSlot) {
	if slot == nil || !slot.rebuilding.CompareAndSwap(false, true) {
		return
	}
	// Checked after taking the flag: a request that read the previous
	// snapshot just before a publish must not start another build.
	if cur := slot.current.Load(); cur == nil || !p.behindStore(cur) {
		slot.rebuilding.Store(false)
		return
	}
	go p.rebuildBehind(orgID, slot)
}

// rebuildBehind is the org's background rebuild worker. It runs until the
// published snapshot matches the store's config or its retries end; the
// schedule and the bound it gives are described above rebuildFirstDelay.
// It works on slot only: once slot is no longer the org's (the org was
// deleted, and maybe given a new slot, while it slept), it exits without
// building, so a recreated org's slot is never rebuilt by an older worker.
func (p *GuardrailPlugin) rebuildBehind(orgID string, slot *orgSlot) {
	defer func() {
		slot.rebuilding.Store(false)
		if p.rebuildDone != nil {
			p.rebuildDone(orgID)
		}
	}()
	first, maxDelay, attempts := p.rebuildSchedule()
	sleep := time.Sleep
	if p.rebuildSleep != nil {
		sleep = p.rebuildSleep
	}
	delay := first
	failures := 0
	var failedHash [32]byte
	warned := false
	for {
		sleep(delay)
		if p.slotFor(orgID) != slot {
			return
		}
		cur := slot.current.Load()
		if !p.behindStore(cur) {
			slot.roundEnded.Store(0)
			return
		}
		if !warned {
			warned = true
			slog.Warn("guardrail snapshot is older than the org config, rebuilding in the background",
				"org_id", orgID,
				"revision", cur.revision,
				"snapshot_age", time.Since(cur.builtAt).Round(time.Millisecond),
			)
		}
		built, err := p.reloadSlot(orgID, false, slot)
		if err == nil || errors.Is(err, errSlotReplaced) {
			slot.roundEnded.Store(0)
			return
		}
		if failures == 0 || built.configHash != failedHash {
			// Each config gets the full number of attempts.
			failures, delay, failedHash = 0, first, built.configHash
		}
		failures++
		if failures >= attempts {
			slot.roundEnded.Store(time.Now().UnixNano())
			slog.Warn("guardrail snapshot rebuild retries ended, previous revision kept",
				"org_id", orgID,
				"revision", cur.revision,
				"attempts", failures,
				"snapshot_age", time.Since(cur.builtAt).Round(time.Millisecond),
			)
			return
		}
		delay = min(delay*2, maxDelay)
	}
}

// rebuildSchedule returns the background rebuild's first delay, maximum
// delay and attempts per config.
func (p *GuardrailPlugin) rebuildSchedule() (first, maxDelay time.Duration, attempts int) {
	first, maxDelay, attempts = rebuildFirstDelay, rebuildMaxDelay, rebuildAttempts
	if p.retryFirst > 0 {
		first = p.retryFirst
	}
	if p.retryMax > 0 {
		maxDelay = p.retryMax
	}
	if p.retryAttempts > 0 {
		attempts = p.retryAttempts
	}
	return first, maxDelay, attempts
}

// countSnapshotEvent adds one to a snapshot counter, if metrics are on.
func (p *GuardrailPlugin) countSnapshotEvent(name, help string) {
	if p.metrics != nil {
		p.metrics.CounterInc(name, help, nil)
	}
}

// buildOrgSnapshot builds every enabled org check of cfg. A check whose
// factory fails is a build failure: it is named in the error, replaced by an
// unavailable stand-in, and the caller must not publish the snapshot. A check
// with no implementation is not a failure; it is skipped, as before. hash and
// hasConfig are the store's hash for cfg and whether the org had a config.
func (p *GuardrailPlugin) buildOrgSnapshot(orgID string, revision uint64, cfg *tenant.OrgConfig, hash [32]byte, hasConfig bool) (*orgSnapshot, error) {
	snap := &orgSnapshot{
		owner: p, orgID: orgID, revision: revision, config: cfg,
		configHash: hash, hasConfig: hasConfig, builtAt: time.Now(),
	}
	if cfg == nil || cfg.Guardrails == nil {
		return snap, nil
	}
	snap.checks = make(map[string]Guardrail, len(cfg.Guardrails.Checks))
	var failed []string
	for _, name := range sortedCheckNames(cfg.Guardrails.Checks) {
		check := cfg.Guardrails.Checks[name]
		if check == nil || !check.Enabled {
			continue
		}
		// Handled by static engine rules.
		if p.engine != nil && p.engine.HasRule(name) {
			continue
		}
		if math.IsNaN(check.ConfidenceThreshold) || math.IsInf(check.ConfidenceThreshold, 0) {
			failed = append(failed, name)
			snap.checks[name] = unbuiltOrgCheck{name: name}
			continue
		}
		if check.ConfidenceThreshold < 0 || check.ConfidenceThreshold > 1 {
			slog.Warn("guardrail threshold is outside 0 to 1: above 1 the check never triggers on its score, below 0 it always does",
				"org_id", orgID, "guardrail", name, "threshold", check.ConfidenceThreshold)
		}
		g, err := p.buildOrgCheck(orgID, name, check)
		if err != nil {
			failed = append(failed, name)
			g = unbuiltOrgCheck{name: name}
		}
		snap.checks[name] = g
	}
	if len(failed) > 0 {
		snap.incomplete = true
		return snap, fmt.Errorf("guardrail checks could not be built: %s", strings.Join(failed, ", "))
	}
	return snap, nil
}

// buildOrgCheck resolves an org check in the order the former name-keyed
// lookup used: a check with its own config is built by the dynamic factory
// first, then the static registry is tried, then the factory with whatever
// config the check has. Dynamic checks are built new for every snapshot and
// never shared with another revision.
func (p *GuardrailPlugin) buildOrgCheck(orgID, name string, check *tenant.GuardrailCheck) (Guardrail, error) {
	tried := false
	if len(check.Config) > 0 && p.dynamicFactory != nil {
		tried = true
		g, err := p.buildDynamicCheck(orgID, name, check.Config)
		if g != nil || err != nil {
			return g, err
		}
	}
	if g, ok := p.registry[name]; ok {
		return g, nil
	}
	if tried || check.Config == nil || p.dynamicFactory == nil {
		return nil, nil
	}
	return p.buildDynamicCheck(orgID, name, check.Config)
}

// buildDynamicCheck calls the dynamic factory. A factory that panics is a
// build failure; the panic value is not reported, since it can echo config.
func (p *GuardrailPlugin) buildDynamicCheck(orgID, name string, cfg map[string]interface{}) (g Guardrail, err error) {
	defer func() {
		if r := recover(); r != nil {
			g, err = nil, fmt.Errorf("guardrail %q could not be built", name)
		}
	}()
	g = p.dynamicFactory(name, cfg)
	if g != nil {
		slog.Info("created dynamic guardrail from org config",
			"name", name,
			"org_id", orgID,
		)
	}
	return g, nil
}

// unbuiltOrgCheck stands in for a check whose factory failed, in a first
// snapshot that has no published revision to fall back to. It fails as an
// unavailable check, so the org's fail_open setting decides the request.
type unbuiltOrgCheck struct {
	redactStandIn
	name string
}

func (c unbuiltOrgCheck) Name() string { return c.name }
func (c unbuiltOrgCheck) Stage() Stage { return StagePre }
func (c unbuiltOrgCheck) Check(context.Context, *CheckInput) *CheckResult {
	return ExecutionFailure("guardrail check could not be built")
}

// RealtimeReady reports the stand-in as unavailable, so a realtime session
// that would bind it as a blocking check is refused before the vendor is
// dialled (validateRealtimeRules), not on its first text unit. BindRealtime
// does not bind it when the org's fail_open admits it or it does not block.
func (c unbuiltOrgCheck) RealtimeReady() error { return ErrRealtimeUnavailable }
