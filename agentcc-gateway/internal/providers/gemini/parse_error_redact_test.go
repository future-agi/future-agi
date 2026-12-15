package gemini

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestParseGeminiErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917GEMINI"
		bearer = "SYNTHBEARER917GEMINI"
		text   = "upstream rejected https://" + host + "/v1beta/models/m:generateContent?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer
	)

	checkClean := func(t *testing.T, label, got string) {
		t.Helper()
		for _, secret := range []string{urlKey, bearer} {
			if strings.Contains(got, secret) {
				t.Errorf("%s leaked %q: %q", label, secret, got)
			}
		}
		if strings.Contains(got, "REDACTEDREDACTED") {
			t.Errorf("%s contains repeated placeholder: %q", label, got)
		}
	}

	t.Run("json_error", func(t *testing.T) {
		body, err := json.Marshal(map[string]any{
			"error": map[string]any{
				"code":    400,
				"message": text,
				"status":  text,
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		e := parseGeminiError(http.StatusBadRequest, body)
		checkClean(t, "Message", e.Message)
		checkClean(t, "Code", e.Code)
		if !strings.Contains(e.Message, host+"/v1beta/models/m:generateContent") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if got := models.RedactCredentials(e.Message); got != e.Message {
			t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
		}
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := parseGeminiError(http.StatusBadGateway, []byte("<html>"+text+"</html>"))
		checkClean(t, "Message", e.Message)
	})

	t.Run("stream_error_fallback", func(t *testing.T) {
		raw, err := json.Marshal(map[string]any{"error": text})
		if err != nil {
			t.Fatal(err)
		}
		e := parseStreamError(string(raw))
		if e == nil {
			t.Fatal("parseStreamError returned nil")
		}
		checkClean(t, "stream Message", e.Message)
	})

	t.Run("control", func(t *testing.T) {
		body := []byte(`{"error":{"code":400,"message":"Invalid argument","status":"INVALID_ARGUMENT"}}`)
		e := parseGeminiError(http.StatusBadRequest, body)
		if e.Code != "provider_INVALID_ARGUMENT" || e.Message != "Invalid argument" {
			t.Errorf("control changed: %+v", e)
		}
	})
}
