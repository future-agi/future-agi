package common

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestNativeHTTPErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917COMMON"
		bearer = "SYNTHBEARER917COMMON"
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

	t.Run("structured_json", func(t *testing.T) {
		body, err := json.Marshal(map[string]any{
			"error": map[string]any{
				"message": text,
				"type":    text,
				"code":    text,
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		e := NativeHTTPError(http.StatusBadRequest, body)
		checkClean(t, "Message", e.Message)
		checkClean(t, "Type", e.Type)
		checkClean(t, "Code", e.Code)
		if !strings.Contains(e.Message, host+"/v1/messages") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if got := models.RedactCredentials(e.Message); got != e.Message {
			t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
		}
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := NativeHTTPError(http.StatusBadGateway, []byte("<html>"+text+"</html>"))
		checkClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, host) {
			t.Errorf("Message lost diagnostic host: %q", e.Message)
		}
	})

	t.Run("control", func(t *testing.T) {
		body := []byte(`{"error":{"type":"rate_limit_error","code":"quota","message":"slow down"}}`)
		e := NativeHTTPError(http.StatusTooManyRequests, body)
		if e.Type != "rate_limit_error" || e.Code != "quota" || e.Message != "slow down" {
			t.Errorf("control changed: %+v", e)
		}
	})
}
