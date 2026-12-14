package rbac

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
)

// Plugin enforces role-based access control as a pipeline plugin.
// Priority 30: runs after auth (20), before guardrails and other plugins.
type Plugin struct {
	store   *rbacpkg.Store
	enabled bool
}

// New creates a new RBAC plugin.
func New(store *rbacpkg.Store, enabled bool) *Plugin {
	return &Plugin{
		store:   store,
		enabled: enabled,
	}
}

func (p *Plugin) Name() string  { return "rbac" }
func (p *Plugin) Priority() int { return 30 } // After auth (20), before the quota (33), guardrails (34) and budget (40).

// ProcessRequest checks role-based permissions.
func (p *Plugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled || p.store == nil {
		return pipeline.ResultContinue()
	}

	// Resolve user identity from auth metadata.
	team := rc.Metadata["key_team"]
	userID := rc.Metadata["auth_key_owner"]
	keyRole := rc.Metadata["key_role"]

	// Determine effective role.
	role := p.store.ResolveRole(team, userID, keyRole)
	rc.Metadata["rbac_role"] = role
	rc.Metadata["rbac_team"] = team

	// Check model access permission on the model named and, when a routing
	// override sent the request to another model, on that model too
	//: both must be allowed, so an alias never widens access. A
	// refusal on the routed model names the requested one.
	if rc.Model != "" {
		for _, model := range rc.PolicyModels() {
			denied := "model '" + rc.Model + "'"
			if model != rc.Model {
				denied += " as routed"
			}
			modelPerm := rbacpkg.Permission("models:" + model)
			if !p.store.HasPermission(role, modelPerm) {
				return pipeline.ResultError(models.ErrForbidden(
					"RBAC: role '" + role + "' does not have access to " + denied,
				))
			}

			// Also check team-level model restrictions (admins bypass).
			if team != "" && !p.store.HasPermission(role, "*") && !p.store.TeamModelAllowed(team, model) {
				return pipeline.ResultError(models.ErrForbidden(
					"RBAC: team '" + team + "' does not have access to " + denied,
				))
			}
		}
	}

	// Check provider access permission. A provider resolved for a fallback
	// model is checked by Engine.Process through AdmitProvider instead, so a
	// refusal moves the request to a later fallback rather than ending it.
	if rc.Provider != "" && rc.FallbackModel == "" {
		providerPerm := rbacpkg.Permission("providers:" + rc.Provider)
		if !p.store.HasPermission(role, providerPerm) {
			return pipeline.ResultError(models.ErrForbidden(
				"RBAC: role '" + role + "' does not have access to provider '" + rc.Provider + "'",
			))
		}
	}

	// Check guardrail override permission.
	if rc.Metadata["x-guardrail-policy"] != "" {
		if !p.store.HasPermission(role, "guardrails:override") {
			return pipeline.ResultError(models.ErrForbidden(
				"RBAC: role '" + role + "' cannot override guardrail policies",
			))
		}
	}

	return pipeline.ResultContinue()
}

// CheckHop holds a hop of the request (a failover pick or a model fallback,
// gateway-v2) to the role and team model checks and the provider check the
// first target passed, on the hop's model and provider. A refusal names the
// requested model, as a routed refusal does, not the hop's.
func (p *Plugin) CheckHop(_ context.Context, rc *models.RequestContext, providerID, model string) *models.APIError {
	if !p.enabled || p.store == nil {
		return nil
	}
	team := rc.Metadata["key_team"]
	role := p.store.ResolveRole(team, rc.Metadata["auth_key_owner"], rc.Metadata["key_role"])
	if model != "" {
		denied := "model '" + rc.Model + "'"
		if rc.Model == "" {
			denied = "model '" + model + "'"
		} else if model != rc.Model {
			denied += " as routed"
		}
		if !p.store.HasPermission(role, rbacpkg.Permission("models:"+model)) {
			return models.ErrForbidden("RBAC: role '" + role + "' does not have access to " + denied)
		}
		if team != "" && !p.store.HasPermission(role, "*") && !p.store.TeamModelAllowed(team, model) {
			return models.ErrForbidden("RBAC: team '" + team + "' does not have access to " + denied)
		}
	}
	if providerID != "" && !p.store.HasPermission(role, rbacpkg.Permission("providers:"+providerID)) {
		return models.ErrForbidden("RBAC: role '" + role + "' does not have access to provider '" + providerID + "'")
	}
	return nil
}

// ProcessResponse is a no-op for RBAC.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// EnforcesModelAccess implements pipeline.ModelRestrictionGate.
func (p *Plugin) EnforcesModelAccess() bool {
	return p != nil && p.enabled && p.store != nil
}

// AdmitModel implements pipeline.ModelAdmission.
func (p *Plugin) AdmitModel(ctx context.Context, rc *models.RequestContext, model string) *models.APIError {
	return p.CheckHop(ctx, rc, "", model)
}

// AdmitProvider implements pipeline.ProviderAdmission.
func (p *Plugin) AdmitProvider(ctx context.Context, rc *models.RequestContext, provider string) *models.APIError {
	return p.CheckHop(ctx, rc, provider, "")
}
