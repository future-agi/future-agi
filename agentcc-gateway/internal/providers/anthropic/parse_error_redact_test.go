package anthropic

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestParseAnthropicErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917ANTH"
		bearer = "SYNTHBEARER917ANTH"
		text   = "upstream rejected https://" + host + "/v1/messages?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer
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
		body, err := json.Marshal(anthropicErrorResponse{
			Type:  "error",
			Error: anthropicErrorDetail{Type: text, Message: text},
		})
		if err != nil {
			t.Fatal(err)
		}
		e := parseAnthropicError(http.StatusBadRequest, body)
		checkClean(t, "Message", e.Message)
		checkClean(t, "Code", e.Code)
		if !strings.Contains(e.Message, host+"/v1/messages") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if got := models.RedactCredentials(e.Message); got != e.Message {
			t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
		}
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := parseAnthropicError(http.StatusBadGateway, []byte("<html>"+text+"</html>"))
		checkClean(t, "Message", e.Message)
	})

	t.Run("stream_error_fallback", func(t *testing.T) {
		e := parseStreamError([]byte("raw stream error: " + text))
		checkClean(t, "stream Message", e.Message)
	})

	t.Run("control", func(t *testing.T) {
		body, _ := json.Marshal(anthropicErrorResponse{
			Type:  "error",
			Error: anthropicErrorDetail{Type: "rate_limit_error", Message: "slow down"},
		})
		e := parseAnthropicError(http.StatusTooManyRequests, body)
		if e.Code != "provider_rate_limit_error" || e.Message != "slow down" {
			t.Errorf("control changed: %+v", e)
		}
	})
}
