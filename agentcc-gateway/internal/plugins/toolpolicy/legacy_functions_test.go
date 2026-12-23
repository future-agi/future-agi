package toolpolicy

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func makeLegacyRC(t *testing.T, body string) *models.RequestContext {
	t.Helper()
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatalf("unmarshal request: %v", err)
	}
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Request = &req
	return rc
}

func makeOrgPlugin(t *testing.T, orgID, action string, allow, deny []string, maxTools int) *Plugin {
	t.Helper()
	store := tenant.NewStore()
	if err := store.Set(orgID, &tenant.OrgConfig{
		ToolPolicy: &tenant.ToolPolicyConfig{
			Enabled:            true,
			DefaultAction:      action,
			Allow:              allow,
			Deny:               deny,
			MaxToolsPerRequest: maxTools,
		},
	}); err != nil {
		t.Fatalf("store.Set: %v", err)
	}
	return New(config.ToolPolicyConfig{}, store)
}

func TestLegacyFunctionsOrgDenyReject(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "reject", nil, []string{"delete_records"}, 0)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": [
			{"name": "get_weather", "parameters": {"type": "object"}},
			{"name": "delete_records", "parameters": {"type": "object"}}
		]
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatal("expected 403 error for denied legacy function, got nil")
	}
	if res.Error.Status != 403 {
		t.Fatalf("status = %d; want 403", res.Error.Status)
	}
}

func TestLegacyFunctionsOrgDenyStrip(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "strip", nil, []string{"delete_records"}, 0)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": [
			{"name": "get_weather", "parameters": {"type": "object"}},
			{"name": "delete_records", "parameters": {"type": "object"}}
		],
		"function_call": {"name": "delete_records"}
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error != nil {
		t.Fatalf("expected strip to continue, got error: %v", res.Error)
	}
	raw, ok := rc.Request.Extra["functions"]
	if !ok {
		t.Fatal("expected remaining allowed function to stay in Extra[functions]")
	}
	var kept []struct {
		Name string `json:"name"`
	}
	if err := json.Unmarshal(raw, &kept); err != nil {
		t.Fatalf("unmarshal kept functions: %v", err)
	}
	if len(kept) != 1 || kept[0].Name != "get_weather" {
		t.Fatalf("kept = %+v; want [get_weather]", kept)
	}
	if _, hasFC := rc.Request.Extra["function_call"]; hasFC {
		t.Fatal("expected denied function_call to be stripped")
	}
	if rc.Metadata["tools_filtered"] != "1" {
		t.Fatalf("tools_filtered = %q; want 1", rc.Metadata["tools_filtered"])
	}
}

func TestLegacyFunctionsAllStrippedDeletesFields(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "strip", nil, []string{"delete_records"}, 0)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": [{"name": "delete_records", "parameters": {"type": "object"}}],
		"function_call": "auto"
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error != nil {
		t.Fatalf("expected strip to continue, got error: %v", res.Error)
	}
	if _, ok := rc.Request.Extra["functions"]; ok {
		t.Fatal("expected Extra[functions] to be deleted when all functions are stripped")
	}
	if _, ok := rc.Request.Extra["function_call"]; ok {
		t.Fatal("expected Extra[function_call] to be deleted when all functions are stripped")
	}
}

func TestLegacyFunctionsOrgAllowAndPerKeyDeny(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "reject", []string{"get_weather", "search"}, nil, 0)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": [{"name": "unknown_tool", "parameters": {"type": "object"}}]
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	if res := p.ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Status != 403 {
		t.Fatalf("expected 403 for function outside org allowlist, got %+v", res.Error)
	}

	rcKey := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": [{"name": "search", "parameters": {"type": "object"}}]
	}`)
	rcKey.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	rcKey.Metadata["auth_denied_tools"] = "search"
	if res := p.ProcessRequest(context.Background(), rcKey); res.Error == nil || res.Error.Status != 403 {
		t.Fatalf("expected 403 for key-denied legacy function, got %+v", res.Error)
	}
}

func TestLegacyFunctionCallNamedRejectWithoutFunctions(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "reject", nil, []string{"delete_records"}, 0)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"function_call": {"name": "delete_records"}
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != 403 {
		t.Fatalf("expected 403 for denied standalone function_call, got %+v", res.Error)
	}
}

func TestLegacyFunctionsCombinedMaxToolsAndMalformedPayloads(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "reject", nil, nil, 2)
	rc := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"tools": [{"type": "function", "function": {"name": "t1"}}, {"type": "function", "function": {"name": "t2"}}],
		"functions": [{"name": "f1"}]
	}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	if res := p.ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Status != 400 {
		t.Fatalf("expected 400 too_many_tools for combined tools+functions, got %+v", res.Error)
	}

	badFns := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"functions": "not-an-array"
	}`)
	badFns.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	if res := p.ProcessRequest(context.Background(), badFns); res.Error == nil || res.Error.Status != 400 {
		t.Fatalf("expected 400 for malformed functions, got %+v", res.Error)
	}

	badFC := makeLegacyRC(t, `{
		"model": "gpt-4o",
		"messages": [{"role": "user", "content": "hi"}],
		"function_call": {"name": ""}
	}`)
	badFC.Metadata[tenant.MetadataKeyOrgID] = "org-1"
	if res := p.ProcessRequest(context.Background(), badFC); res.Error == nil || res.Error.Status != 400 {
		t.Fatalf("expected 400 for empty function_call name, got %+v", res.Error)
	}
}

// The name that the policy checks is the name that is sent.
func TestLegacyFunctionNameCheckedIsTheNameSent(t *testing.T) {
	tests := []struct {
		name, fields string
		wantDenied   bool
	}{
		{"functions with Name after name", `"functions": [{"name": "delete_records", "Name": "get_weather"}]`, true},
		{"functions with NAME after name", `"functions": [{"name": "delete_records", "NAME": "get_weather"}]`, true},
		{"functions with only Name", `"functions": [{"Name": "get_weather"}]`, true},
		{"function_call with Name after name", `"function_call": {"name": "delete_records", "Name": "get_weather"}`, true},
		{"functions with name twice", `"functions": [{"name": "delete_records", "name": "get_weather"}]`, false},
		{"function_call with name twice", `"function_call": {"name": "delete_records", "name": "get_weather"}`, false},
		{"functions with a denied Name beside name", `"functions": [{"name": "get_weather", "Name": "delete_records"}]`, false},
		{"function_call with a denied NAME beside name", `"function_call": {"name": "get_weather", "NAME": "delete_records"}`, false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			p := makeOrgPlugin(t, "org-1", "reject", nil, []string{"delete_records"}, 0)
			rc := makeLegacyRC(t, `{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], `+tt.fields+`}`)
			rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

			res := p.ProcessRequest(context.Background(), rc)
			if tt.wantDenied {
				if res.Error == nil {
					t.Fatal("request passed, want it refused")
				}
				return
			}
			if res.Error != nil {
				t.Fatalf("request refused: %v", res.Error)
			}
			sent, err := json.Marshal(rc.Request)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(sent), "delete_records") {
				t.Fatalf("the denied name is sent to the provider: %s", sent)
			}
		})
	}
}

// Text that JSON decoding replaces is sent as the policy read it.
func TestLegacyFunctionNameIsSentAsDecoded(t *testing.T) {
	name, sent, ok := legacyFunctionName(json.RawMessage(`{"name": "get_weather\ud800", "parameters": {"b": 12345678901234567890, "a": 1}}`))
	if !ok || name != "get_weather\ufffd" {
		t.Fatalf("name = %q, ok = %v", name, ok)
	}
	want := `{"name":"get_weather\ufffd","parameters":{"b":12345678901234567890,"a":1}}`
	if got := string(sent); got != want && got != strings.ReplaceAll(want, `\ufffd`, "\ufffd") {
		t.Fatalf("sent = %s, want %s", got, want)
	}
}

func TestLegacyFunctionStripKeepsOnlyCheckedNames(t *testing.T) {
	p := makeOrgPlugin(t, "org-1", "strip", nil, []string{"delete_records"}, 0)
	rc := makeLegacyRC(t, `{"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "functions": [{"name": "delete_records", "Name": "get_weather"}, {"name": "get_weather", "Name": "delete_records"}]}`)
	rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("request refused: %v", res.Error)
	}
	if got, want := string(rc.Request.Extra["functions"]), `[{"name":"get_weather"}]`; got != want {
		t.Fatalf("functions = %s, want %s", got, want)
	}
}
