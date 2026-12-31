package guardrails

import (
	"context"
	"reflect"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// selectedPrincipal is independent of mutable accounting metadata (stored
// objects may belong to a different creator). The legacy fallback only locates
// policy for unbound internal calls; it never grants a principal or a receipt.
// Such a call cannot complete an applicable blocking inspection decision.
func selectedPrincipal(rc *models.RequestContext) (orgID, keyID string) {
	if orgID, keyID = rc.Inspection.Principal(); orgID != "" && keyID != "" {
		return orgID, keyID
	}
	return rc.Metadata["org_id"], rc.Metadata["auth_key_id"]
}

// selectedConfig reads the principal org's key-policy config pinned to this
// request. Org checks remain on their published snapshot, while a stale or
// incomplete org snapshot can use the current key policies. Both selections
// stay fixed for the request.
func (p *GuardrailPlugin) selectedConfig(rc *models.RequestContext) (string, string, *tenant.GuardrailConfig) {
	orgID, keyID := selectedPrincipal(rc)
	if p.tenantStore == nil || orgID == "" || keyID == "" {
		return orgID, keyID, nil
	}
	snap := p.orgSnapshotFor(rc, orgID)
	return orgID, keyID, p.keyPolicyConfig(rc, orgID, snap)
}

// keyPolicyConfig pins the key-policy portion of an org config for rc. A
// current store config is used only when the org-check snapshot is incomplete
// or the newest build failed on that same config (orgSlot.failedFor). While a
// rebuild is pending, also after an earlier failure, the published snapshot's
// key policies apply. This keeps one request consistent while allowing
// independent key policy updates to take effect after a failed rebuild.
func (p *GuardrailPlugin) keyPolicyConfig(rc *models.RequestContext, orgID string, snap *orgSnapshot) *tenant.GuardrailConfig {
	cfg, _ := p.keyPolicyConfigState(rc, orgID, snap)
	return cfg
}

func (p *GuardrailPlugin) keyPolicyConfigState(rc *models.RequestContext, orgID string, snap *orgSnapshot) (*tenant.GuardrailConfig, bool) {
	held, _ := rc.GuardrailSnapshot.(*requestSnapshots)
	if held != nil && held.owner == p {
		if cfg, ok, behind := held.keyConfig(orgID); ok {
			return cfg, behind
		}
	}
	var cfg *tenant.GuardrailConfig
	current, hash, hasConfig := p.tenantStore.GetWithHash(orgID)
	behind := snap == nil || snap.incomplete
	if snap != nil {
		cfg = snap.guardrailConfig()
		if !behind {
			if slot := p.slotFor(orgID); slot != nil {
				behind = slot.failedFor(hash, hasConfig)
			}
		}
	}
	if behind {
		if current == nil {
			cfg = nil
		} else if current.Guardrails != nil {
			_, keyID := selectedPrincipal(rc)
			cfg = mergeMovedKeyPolicies(cfg, current.Guardrails, keyID)
		} else if cfg != nil {
			copy := *cfg
			copy.KeyPolicies = nil
			cfg = &copy
		}
	}
	if held == nil || held.owner != p {
		held = &requestSnapshots{owner: p}
		rc.GuardrailSnapshot = held
	}
	return held.putKeyConfig(orgID, cfg, behind), behind
}

// mergeMovedKeyPolicies returns current with the key-policy checks of served
// that current moved to its org checks. Those org checks are not built yet, so
// each moved check keeps running from its served policy, unless one of the
// key's current policies already covers it (keyPolicyCheckCovered).
func mergeMovedKeyPolicies(served, current *tenant.GuardrailConfig, keyID string) *tenant.GuardrailConfig {
	if current == nil {
		return nil
	}
	merged := *current
	merged.KeyPolicies = append([]*tenant.KeyGuardrailPolicy(nil), current.KeyPolicies...)
	if served == nil || keyID == "" {
		return &merged
	}
	for _, policy := range served.KeyPoliciesFor(keyID) {
		if policy == nil || strings.EqualFold(policy.Mode, "monitor") {
			continue
		}
		checks := make(map[string]*tenant.GuardrailCheck)
		for name, check := range policy.Checks {
			if check == nil || !check.Enabled {
				continue
			}
			if keyPolicyCheckCovered(current, keyID, name, check) {
				continue
			}
			if orgCheck := current.Checks[name]; orgCheck != nil && orgCheck.Enabled {
				checks[name] = check
			}
		}
		if len(checks) == 0 {
			continue
		}
		copy := *policy
		copy.Checks = checks
		copy.KeyIDs = append([]string(nil), policy.KeyIDs...)
		merged.KeyPolicies = append(merged.KeyPolicies, &copy)
	}
	return &merged
}

// keyPolicyCheckCovered reports whether an Enforce policy that current applies
// to keyID runs the same check as served: equal name, config and threshold,
// with an action at least as strong. A check that shares only the name does
// not cover it.
func keyPolicyCheckCovered(current *tenant.GuardrailConfig, keyID, name string, served *tenant.GuardrailCheck) bool {
	if served == nil || !served.Enabled {
		return false
	}
	for _, policy := range current.KeyPoliciesFor(keyID) {
		if policy == nil || strings.EqualFold(policy.Mode, "monitor") {
			continue
		}
		check := policy.Checks[name]
		if check == nil || !check.Enabled || check.ConfigurationError != served.ConfigurationError ||
			check.ConfidenceThreshold != served.ConfidenceThreshold || !reflect.DeepEqual(check.Config, served.Config) {
			continue
		}
		if keyPolicyActionStrength(check.Action) >= keyPolicyActionStrength(served.Action) {
			return true
		}
	}
	return false
}

func keyPolicyActionStrength(action string) int {
	switch parseAction(action) {
	case ActionBlock:
		return 4
	case ActionRedact:
		return 3
	case ActionWarn:
		return 2
	default:
		return 1
	}
}

// SelectsKeyPolicies reports whether the request's snapshot of its principal
// org selects any key policy for its key, so whether this request runs
// pre-stage key-policy checks, Monitor ones included. It reads the snapshot
// selectedConfig reads, and takes it for the request if the request holds
// none yet, so the response cache uses the same key-policy selection for every
// guardrail stage of the request.
func (p *GuardrailPlugin) SelectsKeyPolicies(rc *models.RequestContext) bool {
	_, keyID, cfg := p.selectedConfig(rc)
	if cfg == nil {
		return false
	}
	return len(cfg.KeyPoliciesFor(keyID)) > 0
}

// selectedCheckStage keeps unavailable checks applicable to the content an
// operation actually serves. An unknown implementation historically defaults to
// PRE; on an exact input-N/A stored read that default must not discard its only
// possible content check. Known stages (including invalid POST leaves) remain
// intact. Exact metadata-only operations still have no content stage to inspect.
func selectedCheckStage(rc *models.RequestContext, g Guardrail) Stage {
	if unavailable, ok := g.(unavailableKeyPolicyCheck); ok && !unavailable.stageKnown {
		contract := rc.Inspection.Contract()
		if contract.Operation != "" && contract.Input == models.InspectionNotApplicable && contract.Reason != "" && contract.Output != models.InspectionNotApplicable {
			return StagePost
		}
	}
	return g.Stage()
}

func inspectionStage(stage Stage) models.InspectionStage {
	if stage == StagePost {
		return models.InspectionOutput
	}
	return models.InspectionInput
}

func inspectionPayload(rc *models.RequestContext, stage Stage) any {
	if stage == StagePost {
		if rc.SelectedGuardrailResponse != nil {
			return rc.SelectedGuardrailResponse
		}
		if rc.GuardrailResponse != nil {
			return rc.GuardrailResponse
		}
		return rc.Response
	}
	if rc.SelectedGuardrailRequest() != nil {
		return rc.SelectedGuardrailRequest()
	}
	if rc.GuardrailRequest != nil {
		return rc.GuardrailRequest
	}
	return rc.Request
}

// inspectionCapability distinguishes an operation declaration from a complete
// payload receipt. Reasons contain capability information, never user content.
func inspectionCapability(rc *models.RequestContext, stage Stage, requireComplete bool) (notApplicable bool, code, reason string) {
	code = "input_guardrail_unsupported"
	explicitReason := rc.GuardrailInputUnsupported
	contract := rc.Inspection.Contract()
	support := contract.Input
	if stage == StagePost {
		code = "output_guardrail_unsupported"
		explicitReason, support = rc.GuardrailOutputUnsupported, contract.Output
	}
	if explicitReason != "" {
		return false, code, explicitReason
	}
	if contract.Operation == "" {
		return false, code, "operation inspection contract is unknown"
	}
	if requireComplete {
		orgID, keyID := rc.Inspection.Principal()
		if orgID == "" || keyID == "" {
			return false, code, "authenticated inspection principal is missing"
		}
	}
	if support == models.InspectionNotApplicable && contract.Reason != "" {
		return true, "", ""
	}
	if support != models.InspectionSupported {
		return false, code, "operation does not support complete stage inspection"
	}
	if requireComplete && !rc.Inspection.IsComplete(inspectionStage(stage), inspectionPayload(rc, stage)) {
		return false, code, "complete payload inspection receipt is missing or stale"
	}
	return false, "", ""
}

// AdmitSelectedOperation is declaration-only preflight. No checker, org/static
// rule, cache, observer, or accounting plugin runs here. Supported stages remain
// required and pending until the actual projected payload has been checked.
func (p *GuardrailPlugin) AdmitSelectedOperation(ctx context.Context, rc *models.RequestContext) *models.APIError {
	orgID, keyID, cfg := p.selectedConfig(rc)
	if cfg == nil {
		return nil
	}
	resolved := p.keyPoliciesForInvocation(ctx, orgID, keyID, cfg)
	if rc.Inspection == nil {
		rc.Inspection = models.NewInspectionState(models.InspectionContract{})
	}
	for _, entry := range resolved.policies {
		if strings.EqualFold(entry.policy.Mode, "monitor") {
			continue
		}
		for _, c := range entry.checks {
			if parseAction(c.check.Action) != ActionBlock {
				continue
			}
			stage := selectedCheckStage(rc, c.g)
			rc.Inspection.Require(inspectionStage(stage))
			if rc.IsStream && stage == StagePost {
				unsupported := unsupportedRouteCheck{name: c.name, code: "stream_guardrail_unsupported", reason: "selected-key blocking output checks require a non-streaming request"}
				return p.refuseKeyPolicyRoute(rc, entry.policy, c, unsupported).Error
			}
			_, code, reason := inspectionCapability(rc, stage, false)
			if reason != "" {
				return p.refuseKeyPolicyRoute(rc, entry.policy, c, unsupportedRouteCheck{name: c.name, code: code, reason: reason}).Error
			}
		}
	}
	p.pinRequiredSnapshot(rc, orgID)
	return nil
}

// AdmitSelectedRequest is shared by ProcessRequest and CheckAccess, but unlike
// ProcessRequest intentionally does not execute legacy org/static rules.
func (p *GuardrailPlugin) AdmitSelectedRequest(ctx context.Context, rc *models.RequestContext) *models.APIError {
	ctx = p.withResolvedKeyPolicies(ctx, rc)
	if err := p.AdmitSelectedOperation(ctx, rc); err != nil {
		return err
	}
	orgID, _, cfg := p.selectedConfig(rc)
	if cfg == nil {
		return nil
	}
	return p.runKeyPolicies(ctx, rc, orgID, cfg, StagePre, nil).Error
}

// AdmitSelectedOutput resolves current reader policy for nonbillable stored
// reads. The same implementation runs in ProcessResponse after org/static work.
func (p *GuardrailPlugin) AdmitSelectedOutput(ctx context.Context, rc *models.RequestContext) *models.APIError {
	return p.admitSelectedOutput(ctx, rc, nil)
}

func (p *GuardrailPlugin) admitSelectedOutput(ctx context.Context, rc *models.RequestContext, diagnostics *postDiagnostics) *models.APIError {
	orgID, _, cfg := p.selectedConfig(rc)
	if cfg == nil {
		return nil
	}
	if rc.Inspection == nil {
		rc.Inspection = models.NewInspectionState(models.InspectionContract{})
	}
	return p.runKeyPolicies(ctx, rc, orgID, cfg, StagePost, diagnostics).Error
}

// refreshInspection is used only around successful, trusted guardrail work that
// began with a complete projection. It cannot upgrade an absent/lossy receipt.
// inspectionStageNotApplicable reports whether the authenticated request has
// an explicit not-applicable contract for stage, without re-fingerprinting
// supported payloads.
func inspectionStageNotApplicable(rc *models.RequestContext, stage Stage) bool {
	if rc == nil || rc.Inspection == nil {
		return false
	}
	orgID, keyID := rc.Inspection.Principal()
	if orgID == "" || keyID == "" {
		return false
	}
	contract := rc.Inspection.Contract()
	if contract.Operation == "" || contract.Reason == "" {
		return false
	}
	if stage == StagePost {
		return rc.GuardrailOutputUnsupported == "" && contract.Output == models.InspectionNotApplicable
	}
	return rc.GuardrailInputUnsupported == "" && contract.Input == models.InspectionNotApplicable
}

func refreshInspection(rc *models.RequestContext, stage Stage, wasComplete bool) {
	if wasComplete {
		rc.Inspection.RefreshComplete(inspectionStage(stage), inspectionPayload(rc, stage))
	}
}
