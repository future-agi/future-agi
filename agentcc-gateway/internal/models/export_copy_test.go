package models

import (
	"strings"
	"testing"
)

func TestIsCredentialMetadataKey(t *testing.T) {
	credentials := []string{
		// The credential headers the request log masks.
		"authorization", "Authorization", "proxy-authorization", "cookie",
		"set-cookie", "api-key", "x-api-key", "X-Api-Key", "x-goog-api-key",
		"x-goog-iam-authorization-token", "x-secret-key", "x-auth-token",
		"x-amz-security-token", "x-webhook-secret", "x-agentcc-provider-key",
		// Caller and key metadata names shaped like a credential.
		"api_key", "openai_api_key", "apiKey", "access_token", "refresh_token",
		"idToken", "client_secret", "db_password", "private_key",
		"key_webhook_secret", "service_account_credentials",
	}
	for _, key := range credentials {
		if !IsCredentialMetadataKey(key) {
			t.Errorf("IsCredentialMetadataKey(%q) = false, want true", key)
		}
	}

	kept := []string{
		"key", "cache_key", "auth_key_id", "auth_key_name", "auth_key_owner",
		"api_key_id", "key_type", "input_tokens", "output_tokens",
		"input_token_warning", "ratelimit_tokens_remaining",
		"model_max_output_tokens", "org_id", "session_id",
		"gen_ai.conversation.id", "author", "monkey", "cost_center",
		"x-guardrail-policy",
	}
	for _, key := range kept {
		if IsCredentialMetadataKey(key) {
			t.Errorf("IsCredentialMetadataKey(%q) = true, want false", key)
		}
	}
}

func TestExportMetadata_LeavesCredentialsOut(t *testing.T) {
	const gatewayKey = "sk-agentcc-export-test-0000000000"
	md := map[string]string{
		"authorization":  "Bearer " + gatewayKey,
		"x_api_key":      gatewayKey,
		"forwarded_auth": "bearer " + gatewayKey,
		"org_id":         "org-1",
		"input_tokens":   "12",
		"plan":           "Basic plan",
		"note":           "Bearer of good news",
	}

	out := ExportMetadata(md)

	for _, key := range []string{"authorization", "x_api_key", "forwarded_auth"} {
		if _, ok := out[key]; ok {
			t.Errorf("export kept %q", key)
		}
	}
	for k, v := range out {
		if strings.Contains(v, gatewayKey) {
			t.Errorf("export kept the gateway key under %q", k)
		}
	}
	for _, key := range []string{"org_id", "input_tokens", "plan", "note"} {
		if out[key] != md[key] {
			t.Errorf("export[%q] = %q, want %q", key, out[key], md[key])
		}
	}

	if md["authorization"] == "" || md["x_api_key"] == "" {
		t.Error("the request's own metadata was changed")
	}
	out["org_id"] = "org-2"
	if md["org_id"] != "org-1" {
		t.Error("the export shares the request's map")
	}
}

// A credential stored under a name that is not shaped like one, such as key
// metadata the auth plugin copies in as key_<name>, is recognised by its value.
func TestExportMetadata_LeavesCredentialValuesOut(t *testing.T) {
	dropped := map[string]string{
		"key_openai":   "sk-" + strings.Repeat("a", 24),
		"key_google":   "AIza" + strings.Repeat("b", 35),
		"key_groq":     "gsk_" + strings.Repeat("c", 24),
		"key_aws":      "AKIA" + strings.Repeat("D", 16),
		"forwarded":    "Bearer " + strings.Repeat("e", 16),
		"upstream":     "Basic " + strings.Repeat("Zm9v", 5),
		"quoted_later": "token=" + "sk-" + strings.Repeat("f", 24),
	}
	kept := map[string]string{
		"model":    "gpt-4o",
		"plan":     "Basic plan for the whole team",
		"note":     "Bearer of good news, once again",
		"short_sk": "sk-" + strings.Repeat("g", 8),
		"region":   "us-east-1",
		"trace":    strings.Repeat("h", 40),
	}
	md := make(map[string]string, len(dropped)+len(kept))
	for k, v := range dropped {
		md[k] = v
	}
	for k, v := range kept {
		md[k] = v
	}

	out := ExportMetadata(md)

	for k := range dropped {
		if _, ok := out[k]; ok {
			t.Errorf("export kept %q = %q", k, md[k])
		}
	}
	for k, v := range kept {
		if out[k] != v {
			t.Errorf("export[%q] = %q, want %q", k, out[k], v)
		}
	}
}

func TestExportMetadata_NilWhenNothingLeft(t *testing.T) {
	if got := ExportMetadata(nil); got != nil {
		t.Errorf("ExportMetadata(nil) = %v, want nil", got)
	}
	only := map[string]string{"authorization": "Bearer sk-agentcc-export-test-1111"}
	if got := ExportMetadata(only); got != nil {
		t.Errorf("ExportMetadata(credentials only) = %v, want nil", got)
	}
}
