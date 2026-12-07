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
func (p *Plugin) Priority() int { return 30 } // After auth (20), before budget/guardrails.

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

	// Check model access permission.
	if err := p.modelRefusal(role, team, rc.Model); err != nil {
		return pipeline.ResultError(err)
	}

	// Check provider access permission. A provider resolved for a fallback
	// model is checked by Engine.Process through AdmitProvider instead, so a
	// refusal moves the request to a later fallback rather than ending it.
	if rc.FallbackModel == "" {
		if err := p.providerRefusal(role, rc.Provider); err != nil {
			return pipeline.ResultError(err)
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

// AdmitModel applies the role and team model checks to a model the gateway
// uses in place of the requested one (pipeline.ModelAdmission).
func (p *Plugin) AdmitModel(_ context.Context, rc *models.RequestContext, model string) *models.APIError {
	if !p.enabled || p.store == nil {
		return nil
	}
	team := rc.Metadata["key_team"]
	role := p.store.ResolveRole(team, rc.Metadata["auth_key_owner"], rc.Metadata["key_role"])
	return p.modelRefusal(role, team, model)
}

// AdmitProvider applies the role's provider permission to a provider the
// gateway moves the request to after this plugin ran (pipeline.ProviderAdmission).
func (p *Plugin) AdmitProvider(_ context.Context, rc *models.RequestContext, provider string) *models.APIError {
	if !p.enabled || p.store == nil {
		return nil
	}
	role := p.store.ResolveRole(rc.Metadata["key_team"], rc.Metadata["auth_key_owner"], rc.Metadata["key_role"])
	return p.providerRefusal(role, provider)
}

// providerRefusal reports why role may not use provider, or nil if it may.
func (p *Plugin) providerRefusal(role, provider string) *models.APIError {
	if provider == "" {
		return nil
	}
	if !p.store.HasPermission(role, rbacpkg.Permission("providers:"+provider)) {
		return models.ErrForbidden(
			"RBAC: role '" + role + "' does not have access to provider '" + provider + "'",
		)
	}
	return nil
}

// modelRefusal reports why role, on team, may not use model, or nil if it may.
func (p *Plugin) modelRefusal(role, team, model string) *models.APIError {
	if model == "" {
		return nil
	}
	if !p.store.HasPermission(role, rbacpkg.Permission("models:"+model)) {
		return models.ErrForbidden(
			"RBAC: role '" + role + "' does not have access to model '" + model + "'",
		)
	}
	// Also check team-level model restrictions (admins bypass).
	if team != "" && !p.store.HasPermission(role, "*") && !p.store.TeamModelAllowed(team, model) {
		return models.ErrForbidden(
			"RBAC: team '" + team + "' does not have access to model '" + model + "'",
		)
	}
	return nil
}

// ProcessResponse is a no-op for RBAC.
func (p *Plugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
