package openai

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

const (
	peRedactHost   = "api.provider.invalid"
	peRedactURLKey = "SYNTHURLKEY917OPENAI"
	peRedactBearer = "SYNTHBEARER917OPENAI"
	peRedactText   = "upstream rejected https://" + peRedactHost + "/v1/chat?alt=sse&key=" + peRedactURLKey + " with Authorization: Bearer " + peRedactBearer
)

func peRedactJSONBody(t *testing.T, msg, errType, code string) []byte {
	t.Helper()
	b, err := json.Marshal(map[string]any{
		"error": map[string]any{
			"message": msg,
			"type":    errType,
			"code":    code,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func peRedactCheckClean(t *testing.T, label, got string) {
	t.Helper()
	for _, secret := range []string{peRedactURLKey, peRedactBearer} {
		if strings.Contains(got, secret) {
			t.Errorf("%s leaked %q: %q", label, secret, got)
		}
	}
	for _, bad := range []string{"REDACTEDREDACTED", "[redacted][redacted]", "REDACTED[redacted]", "[redacted]REDACTED"} {
		if strings.Contains(got, bad) {
			t.Errorf("%s contains repeated redaction marker %q: %q", label, bad, got)
		}
	}
}

func TestParseProviderErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	t.Run("json_message", func(t *testing.T) {
		e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, peRedactText, "invalid_request_error", "invalid_value"))
		peRedactCheckClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, peRedactHost+"/v1/chat") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if e.Type != "invalid_request_error" || e.Code != "invalid_value" {
			t.Errorf("ordinary Type/Code changed: type=%q code=%q", e.Type, e.Code)
		}
	})

	t.Run("json_type_and_code", func(t *testing.T) {
		e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, "request rejected", peRedactText, peRedactText))
		peRedactCheckClean(t, "Type", e.Type)
		peRedactCheckClean(t, "Code", e.Code)
		if !strings.Contains(e.Type, peRedactHost) || !strings.Contains(e.Code, peRedactHost) {
			t.Errorf("Type/Code lost diagnostic host: type=%q code=%q", e.Type, e.Code)
		}
	})

	t.Run("reserved_gateway_code", func(t *testing.T) {
		reserved := "agent_" + peRedactText
		e := parseProviderError(http.StatusForbidden, peRedactJSONBody(t, "request rejected", "invalid_request_error", reserved))
		if e.Code != models.CodeProviderError {
			t.Fatalf("Code = %q, want %q", e.Code, models.CodeProviderError)
		}
		meta, _ := e.Metadata.(map[string]any)
		providerCode, _ := meta["provider_code"].(string)
		if providerCode == "" {
			t.Fatalf("metadata.provider_code missing: %+v", e.Metadata)
		}
		peRedactCheckClean(t, "metadata.provider_code", providerCode)
		if !strings.Contains(providerCode, peRedactHost) {
			t.Errorf("metadata.provider_code lost diagnostic host: %q", providerCode)
		}
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := parseProviderError(http.StatusBadGateway, []byte("<html>"+peRedactText+"</html>"))
		peRedactCheckClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, peRedactHost+"/v1/chat") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
	})

	t.Run("raw_fallback_truncated", func(t *testing.T) {
		const bearer = "SYNTHBEARERLONGTRUNCATED917"
		tokenPhrase := "Authorization: Bearer " + bearer
		lead := "<html>"
		for keep := 0; keep <= len(tokenPhrase); keep++ {
			filler := 500 - len(lead) - 1 - keep
			body := lead + strings.Repeat("x", filler) + " " + tokenPhrase + "</html>"
			e := parseProviderError(http.StatusBadGateway, []byte(body))
			if strings.Contains(e.Message, bearer[:8]) {
				t.Fatalf("keep %d: truncated fallback leaked bearer prefix: %q", keep, e.Message)
			}
			if !strings.HasSuffix(e.Message, "...") && !strings.HasSuffix(e.Message, "</html>") {
				t.Errorf("keep %d: unexpected suffix: %q", keep, e.Message)
			}
		}
	})

	t.Run("stream_error_envelope", func(t *testing.T) {
		data, err := json.Marshal(map[string]any{
			"error": map[string]any{
				"message": peRedactText,
				"code":    502,
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		e, _ := streamErrorEnvelope(data)
		if e == nil {
			t.Fatal("streamErrorEnvelope returned nil")
		}
		peRedactCheckClean(t, "stream Message", e.Message)
		if !strings.Contains(e.Message, peRedactHost+"/v1/chat") {
			t.Errorf("stream Message lost diagnostic URL context: %q", e.Message)
		}
	})

	t.Run("control", func(t *testing.T) {
		cleanMsg := "model not found; see https://" + peRedactHost + "/docs?alt=sse"
		e := parseProviderError(http.StatusNotFound, peRedactJSONBody(t, cleanMsg, "not_found", "model_not_found"))
		if e.Message != cleanMsg || e.Type != "not_found" || e.Code != "model_not_found" {
			t.Errorf("control error changed: %+v", e)
		}
	})
}

func TestParseProviderErrorRedactionIsIdempotentAcrossWriters(t *testing.T) {
	e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, peRedactText, peRedactText, peRedactText))
	peRedactCheckClean(t, "parsed Message", e.Message)

	if got := models.RedactCredentials(e.Message); got != e.Message {
		t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
	}
	if got := models.RedactCredentials(e.Type); got != e.Type {
		t.Errorf("models.RedactCredentials changed parsed Type:\n  parsed: %q\n  second: %q", e.Type, got)
	}
	if got := models.RedactCredentials(e.Code); got != e.Code {
		t.Errorf("models.RedactCredentials changed parsed Code:\n  parsed: %q\n  second: %q", e.Code, got)
	}
	if got := privacy.RedactCredentials(e.Message, func(string) string { return "REDACTED" }); got != e.Message {
		t.Errorf("privacy.RedactCredentials(REDACTED) changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
	}

	attemptMsg := privacy.RedactCredentials(e.Message, func(string) string { return "[redacted]" })
	peRedactCheckClean(t, "attempt Message", attemptMsg)
	if !strings.Contains(attemptMsg, peRedactHost+"/v1/chat") || !strings.Contains(attemptMsg, "alt=sse") {
		t.Errorf("attempt Message lost diagnostic URL context: %q", attemptMsg)
	}
}


func TestParseProviderErrorWithholdsCutNonJSONAndReadCapBodies(t *testing.T) {
	t.Run("registered_credential_straddling_500_byte_cut", func(t *testing.T) {
		straddling := "org-custom-cred-prefix-998877665544332211"
		models.AddConfigSecrets(straddling)
		prefix := strings.Repeat("x", 490)
		raw := []byte(prefix + straddling + " trailing details")
		e := parseProviderError(http.StatusBadGateway, raw)
		if strings.Contains(e.Message, "org-custom-cred") {
			t.Fatalf("cut non-JSON error body leaked credential prefix: %q", e.Message)
		}
		if e.Message != "The provider returned an error whose details are not shown." {
			t.Fatalf("expected fixed withheld message, got %q", e.Message)
		}
	})

	t.Run("provider_apikey_straddling_500_byte_cut", func(t *testing.T) {
		provKey := "provider-byok-key-straddle-5544332211"
		prov := &Provider{apiKey: provKey}
		prefix := strings.Repeat("y", 492)
		raw := []byte(prefix + provKey + " trailing details")
		e := prov.parseError(http.StatusBadGateway, "", raw)
		if strings.Contains(e.Message, "provider-byok-key") {
			t.Fatalf("cut non-JSON error body leaked provider apiKey prefix: %q", e.Message)
		}
		if e.Message != "The provider returned an error whose details are not shown." {
			t.Fatalf("expected fixed withheld message, got %q", e.Message)
		}
	})

	t.Run("body_cut_at_10mib_read_cap", func(t *testing.T) {
		oversized := make([]byte, 10*1024*1024+1)
		for i := range oversized {
			oversized[i] = 'a'
		}
		e := parseProviderError(http.StatusBadGateway, oversized)
		if e.Message != "The provider returned an error whose details are not shown." {
			t.Fatalf("expected fixed withheld message for oversized body, got %q", e.Message)
		}
	})
}
