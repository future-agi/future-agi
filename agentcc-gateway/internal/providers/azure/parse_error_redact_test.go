package azure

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
	peRedactURLKey = "SYNTHURLKEY917AZURE"
	peRedactBearer = "SYNTHBEARER917AZURE"
	peRedactText   = "upstream rejected https://" + peRedactHost + "/openai/deployments/gpt-4o?api-version=2024-10-21&key=" + peRedactURLKey + " with Authorization: Bearer " + peRedactBearer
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

func TestAzureParseProviderErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	t.Run("json_message", func(t *testing.T) {
		e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, peRedactText, "invalid_request_error", "DeploymentNotFound"))
		peRedactCheckClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, peRedactHost+"/openai/deployments/gpt-4o") || !strings.Contains(e.Message, "api-version=2024-10-21") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if e.Type != "invalid_request_error" || e.Code != "DeploymentNotFound" {
			t.Errorf("ordinary Type/Code changed: type=%q code=%q", e.Type, e.Code)
		}
	})

	t.Run("json_type_and_code", func(t *testing.T) {
		e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, "request rejected", peRedactText, peRedactText))
		peRedactCheckClean(t, "Type", e.Type)
		peRedactCheckClean(t, "Code", e.Code)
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
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := parseProviderError(http.StatusBadGateway, []byte("<html>"+peRedactText+"</html>"))
		peRedactCheckClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, peRedactHost) {
			t.Errorf("Message lost diagnostic host: %q", e.Message)
		}
	})

	t.Run("raw_fallback_truncated", func(t *testing.T) {
		const bearer = "SYNTHBEARERLONGTRUNCATEDAZURE917"
		tokenPhrase := "Authorization: Bearer " + bearer
		lead := "<html>"
		for keep := 0; keep <= len(tokenPhrase); keep++ {
			filler := 500 - len(lead) - 1 - keep
			body := lead + strings.Repeat("x", filler) + " " + tokenPhrase + "</html>"
			e := parseProviderError(http.StatusBadGateway, []byte(body))
			if strings.Contains(e.Message, bearer[:8]) {
				t.Fatalf("keep %d: truncated fallback leaked bearer prefix: %q", keep, e.Message)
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
	})

	t.Run("stream_error_value", func(t *testing.T) {
		data, err := json.Marshal(map[string]any{"error": peRedactText})
		if err != nil {
			t.Fatal(err)
		}
		e := streamErrorValue(data)
		if e == nil {
			t.Fatal("streamErrorValue returned nil")
		}
		peRedactCheckClean(t, "stream value Message", e.Message)
	})

	t.Run("idempotent_across_writers", func(t *testing.T) {
		e := parseProviderError(http.StatusBadRequest, peRedactJSONBody(t, peRedactText, peRedactText, peRedactText))
		if got := models.RedactCredentials(e.Message); got != e.Message {
			t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
		}
		attemptMsg := privacy.RedactCredentials(e.Message, func(string) string { return "[redacted]" })
		peRedactCheckClean(t, "attempt Message", attemptMsg)
	})

	t.Run("control", func(t *testing.T) {
		cleanMsg := "deployment not found; see https://" + peRedactHost + "/docs"
		e := parseProviderError(http.StatusNotFound, peRedactJSONBody(t, cleanMsg, "not_found", "DeploymentNotFound"))
		if e.Message != cleanMsg || e.Type != "not_found" || e.Code != "DeploymentNotFound" {
			t.Errorf("control error changed: %+v", e)
		}
	})
}
