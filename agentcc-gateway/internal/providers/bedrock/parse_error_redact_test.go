package bedrock

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestParseBedrockErrorRedactsURLKeyAndBearerToken(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917BEDROCK"
		bearer = "SYNTHBEARER917BEDROCK"
		text   = "upstream rejected https://" + host + "/model/invoke?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer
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
			"message": text,
			"type":    "ValidationException",
		})
		if err != nil {
			t.Fatal(err)
		}
		e := parseBedrockError(http.StatusBadRequest, body)
		checkClean(t, "Message", e.Message)
		if !strings.Contains(e.Message, host+"/model/invoke") || !strings.Contains(e.Message, "alt=sse") {
			t.Errorf("Message lost diagnostic URL context: %q", e.Message)
		}
		if got := models.RedactCredentials(e.Message); got != e.Message {
			t.Errorf("models.RedactCredentials changed parsed Message:\n  parsed: %q\n  second: %q", e.Message, got)
		}
	})

	t.Run("raw_fallback", func(t *testing.T) {
		e := parseBedrockError(http.StatusBadGateway, []byte("<html>"+text+"</html>"))
		checkClean(t, "Message", e.Message)
	})

	t.Run("control", func(t *testing.T) {
		e := parseBedrockError(http.StatusNotFound, []byte(`{"message":"Model not found","type":"not_found"}`))
		if e.Message != "Model not found" || e.Type != "not_found" {
			t.Errorf("control changed: %+v", e)
		}
	})
}
