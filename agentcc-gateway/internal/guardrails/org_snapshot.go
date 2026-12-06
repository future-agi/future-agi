package guardrails

import (
	"context"
	"fmt"
	"log/slog"
	"strings"
	"sync/atomic"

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
// Key-policy checks are not part of the snapshot. They stay in the dynamic
// cache, whose keys include a hash of each check's config.
type orgSnapshot struct {
	owner    *GuardrailPlugin // the plugin that built it
	orgID    string
	revision uint64
	config   *tenant.OrgConfig    // nil when the org has no config
	checks   map[string]Guardrail // enabled org checks by name; nil value = no implementation
}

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
}

// ReloadOrg builds every org check of the org's current config into a new
// snapshot and publishes it under a new revision in one swap. If any check
// fails to build, nothing is published: the previous snapshot keeps serving
// under its own revision, and the error is returned and logged. The error
// names the checks only, never their config.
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
	// The revision is taken and the config read under one lock, so a higher
	// revision always holds a config read no earlier than a lower one.
	p.snapshotMu.Lock()
	slot := p.orgSlots[orgID]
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
	cfg := p.tenantStore.Get(orgID)
	p.snapshotMu.Unlock()

	built, err := p.buildOrgSnapshot(orgID, revision, cfg)
	if err != nil {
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
		return built, err
	}
	for {
		cur := slot.current.Load()
		if cur != nil && cur.revision > revision {
			// A newer config is already serving; this build is discarded.
			return built, nil
		}
		if slot.current.CompareAndSwap(cur, built) {
			return built, nil
		}
	}
}

// publishedOrgSnapshot returns the org's published snapshot, or nil.
func (p *GuardrailPlugin) publishedOrgSnapshot(orgID string) *orgSnapshot {
	p.snapshotMu.RLock()
	slot := p.orgSlots[orgID]
	p.snapshotMu.RUnlock()
	if slot == nil {
		return nil
	}
	return slot.current.Load()
}

// orgSnapshotFor returns the snapshot rc uses for the org: the one it already
// holds, else the published one. An org with a config but no snapshot yet has
// its first one built here. A request never rebuilds because the store is
// ahead of the published snapshot: a config change is published by
// InvalidateDynamicCache, and until that finishes requests keep the previous
// revision.
func (p *GuardrailPlugin) orgSnapshotFor(rc *models.RequestContext, orgID string) *orgSnapshot {
	if p.tenantStore == nil || orgID == "" {
		return nil
	}
	if held, ok := rc.GuardrailSnapshot.(*orgSnapshot); ok && held != nil && held.owner == p && held.orgID == orgID {
		return held
	}
	snap := p.publishedOrgSnapshot(orgID)
	if snap == nil {
		if p.tenantStore.Get(orgID) == nil {
			return nil
		}
		built, _ := p.reloadOrg(orgID, true)
		if snap = p.publishedOrgSnapshot(orgID); snap == nil {
			// The first build failed, so there is no revision to fall back
			// to. Its failed checks are unavailable stand-ins; it serves this
			// request only and is never published.
			snap = built
		}
	}
	rc.GuardrailSnapshot = snap
	return snap
}

// buildOrgSnapshot builds every enabled org check of cfg. A check whose
// factory fails is a build failure: it is named in the error, replaced by an
// unavailable stand-in, and the caller must not publish the snapshot. A check
// with no implementation is not a failure; it is skipped, as before.
func (p *GuardrailPlugin) buildOrgSnapshot(orgID string, revision uint64, cfg *tenant.OrgConfig) (*orgSnapshot, error) {
	snap := &orgSnapshot{owner: p, orgID: orgID, revision: revision, config: cfg}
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
		g, err := p.buildOrgCheck(orgID, name, check)
		if err != nil {
			failed = append(failed, name)
			g = unbuiltOrgCheck{name: name}
		}
		snap.checks[name] = g
	}
	if len(failed) > 0 {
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
type unbuiltOrgCheck struct{ name string }

func (c unbuiltOrgCheck) Name() string { return c.name }
func (c unbuiltOrgCheck) Stage() Stage { return StagePre }
func (c unbuiltOrgCheck) Check(context.Context, *CheckInput) *CheckResult {
	return ExecutionFailure("guardrail check could not be built")
}
