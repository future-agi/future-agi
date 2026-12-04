package rbac

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

var _ pipeline.ModelAdmission = (*Plugin)(nil)
var _ pipeline.ProviderAdmission = (*Plugin)(nil)

func TestAdmitProvider_RoleMustHoldProviderPermission(t *testing.T) {
	p := New(testStore(), true)
	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "bob"})
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("requested provider refused: %s", result.Error.Message)
	}
	if err := p.AdmitProvider(context.Background(), rc, "anthropic"); err == nil || err.Status != 403 {
		t.Fatalf("provider outside the role's permissions admitted: %+v", err)
	}
	if err := p.AdmitProvider(context.Background(), rc, "openai"); err != nil {
		t.Fatalf("provider the role holds refused: %s", err.Message)
	}
	admin := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "alice", "key_team": "eng"})
	if err := p.AdmitProvider(context.Background(), admin, "anthropic"); err != nil {
		t.Fatalf("admin refused: %s", err.Message)
	}
	if err := New(testStore(), false).AdmitProvider(context.Background(), rc, "anthropic"); err != nil {
		t.Fatalf("disabled plugin refused: %s", err.Message)
	}
}

// The provider resolved for a fallback model is left to AdmitProvider, which
// Engine.Process runs at this plugin's place in the order.
func TestProcessRequest_LeavesFallbackProviderToAdmitProvider(t *testing.T) {
	p := New(testStore(), true)
	rc := makeRC("gpt-4o", "anthropic", map[string]string{"auth_key_owner": "bob"})
	if result := p.ProcessRequest(context.Background(), rc); result.Error == nil || result.Error.Status != 403 {
		t.Fatalf("provider outside the role's permissions admitted for the requested model: %+v", result.Error)
	}
	rc = makeRC("gpt-4o", "anthropic", map[string]string{"auth_key_owner": "bob"})
	rc.FallbackModel = "gpt-3.5-turbo"
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("fallback's provider refused by the request check: %s", result.Error.Message)
	}
	if err := p.AdmitProvider(context.Background(), rc, rc.Provider); err == nil || err.Status != 403 {
		t.Fatalf("fallback's provider admitted: %+v", err)
	}
}

func TestAdmitModel_RoleMustHoldModelPermission(t *testing.T) {
	p := New(testStore(), true)
	// bob has no team, so the default role (member) applies.
	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "bob"})
	if result := p.ProcessRequest(context.Background(), rc); result.Error != nil {
		t.Fatalf("requested model refused: %s", result.Error.Message)
	}
	err := p.AdmitModel(context.Background(), rc, "llama-3")
	if err == nil || err.Status != 403 {
		t.Fatalf("model outside the role's permissions admitted: %+v", err)
	}
	if err := p.AdmitModel(context.Background(), rc, "gpt-3.5-turbo"); err != nil {
		t.Fatalf("model the role holds refused: %s", err.Message)
	}
}

func TestAdmitModel_RespectsTeamModelList(t *testing.T) {
	p := New(testStore(), true)
	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "bob", "key_team": "eng"})
	// member holds models:gpt-3.5-turbo, but team eng allows only gpt-4o.
	if err := p.AdmitModel(context.Background(), rc, "gpt-3.5-turbo"); err == nil || err.Status != 403 {
		t.Fatalf("model outside the team's list admitted: %+v", err)
	}
	if err := p.AdmitModel(context.Background(), rc, "gpt-4o"); err != nil {
		t.Fatalf("team model refused: %s", err.Message)
	}
}

func TestAdmitModel_AdminKeepsFullAccess(t *testing.T) {
	p := New(testStore(), true)
	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "alice", "key_team": "eng"})
	if err := p.AdmitModel(context.Background(), rc, "gpt-3.5-turbo"); err != nil {
		t.Fatalf("admin refused: %s", err.Message)
	}
}

func TestAdmitModel_DisabledOrNoStoreAdmits(t *testing.T) {
	rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_owner": "bob"})
	if err := New(testStore(), false).AdmitModel(context.Background(), rc, "llama-3"); err != nil {
		t.Fatalf("disabled plugin refused: %s", err.Message)
	}
	if err := New(nil, true).AdmitModel(context.Background(), rc, "llama-3"); err != nil {
		t.Fatalf("plugin without a store refused: %s", err.Message)
	}
}
