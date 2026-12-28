package toolpolicy

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestToolPolicy_CaseInsensitiveTopLevelKeys(t *testing.T) {
	t.Run("denied tool in capitalized Tools is rejected", func(t *testing.T) {
		p := makeOrgPlugin(t, "org-1", "reject", nil, []string{"delete_records"}, 0)
		rc := makeLegacyRC(t, `{
			"model": "gpt-4o",
			"messages": [{"role": "user", "content": "hi"}],
			"Tools": [
				{"type": "function", "function": {"name": "delete_records", "parameters": {"type": "object"}}}
			]
		}`)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil || res.Error.Status != 403 {
			t.Fatalf("got error %v, want 403 for denied tool in Tools", res.Error)
		}
	})

	t.Run("denied tool in capitalized Tools is stripped and variant key removed", func(t *testing.T) {
		p := makeOrgPlugin(t, "org-1", "strip", nil, []string{"delete_records"}, 0)
		rc := makeLegacyRC(t, `{
			"model": "gpt-4o",
			"messages": [{"role": "user", "content": "hi"}],
			"Tools": [
				{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}},
				{"type": "function", "function": {"name": "delete_records", "parameters": {"type": "object"}}}
			]
		}`)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("expected strip to continue, got error: %v", res.Error)
		}
		if _, exists := rc.Request.Extra["Tools"]; exists {
			t.Fatal("expected Extra[\"Tools\"] to be removed after folding")
		}
		if len(rc.Request.Tools) != 1 || rc.Request.Tools[0].Function.Name != "get_weather" {
			t.Fatalf("Tools = %+v, want only get_weather", rc.Request.Tools)
		}
	})

	t.Run("denied function in capitalized Functions is rejected", func(t *testing.T) {
		p := makeOrgPlugin(t, "org-1", "reject", nil, []string{"delete_records"}, 0)
		rc := makeLegacyRC(t, `{
			"model": "gpt-4o",
			"messages": [{"role": "user", "content": "hi"}],
			"Functions": [
				{"name": "delete_records", "parameters": {"type": "object"}}
			]
		}`)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil || res.Error.Status != 403 {
			t.Fatalf("got error %v, want 403 for denied function in Functions", res.Error)
		}
	})

	t.Run("denied function in capitalized Functions and Function_Call is stripped", func(t *testing.T) {
		p := makeOrgPlugin(t, "org-1", "strip", nil, []string{"delete_records"}, 0)
		rc := makeLegacyRC(t, `{
			"model": "gpt-4o",
			"messages": [{"role": "user", "content": "hi"}],
			"Functions": [
				{"name": "get_weather", "parameters": {"type": "object"}},
				{"name": "delete_records", "parameters": {"type": "object"}}
			],
			"Function_Call": {"name": "delete_records"}
		}`)
		rc.Metadata[tenant.MetadataKeyOrgID] = "org-1"

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error != nil {
			t.Fatalf("expected strip to continue, got error: %v", res.Error)
		}
		if _, exists := rc.Request.Extra["Functions"]; exists {
			t.Fatal("expected Extra[\"Functions\"] to be removed")
		}
		if _, exists := rc.Request.Extra["Function_Call"]; exists {
			t.Fatal("expected Extra[\"Function_Call\"] to be removed")
		}
		if _, exists := rc.Request.Extra["function_call"]; exists {
			t.Fatal("expected denied function_call to be stripped")
		}
		var kept []struct {
			Name string `json:"name"`
		}
		if err := json.Unmarshal(rc.Request.Extra["functions"], &kept); err != nil {
			t.Fatalf("unmarshal kept functions: %v", err)
		}
		if len(kept) != 1 || kept[0].Name != "get_weather" {
			t.Fatalf("kept functions = %+v, want only get_weather", kept)
		}
	})
}
