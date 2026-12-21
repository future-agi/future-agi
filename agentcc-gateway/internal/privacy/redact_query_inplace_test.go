package privacy_test

import (
	"errors"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// A URL with a sensitive query key and a key=value pair inside another
// parameter's value: the URL rules replace the key, and the key=value
// pattern must still see the pair as written. Re-encoding the whole query
// turned "password=..." into "password%3D...", which no pattern matches, so
// the value reached the request log's attempts[].error_message.
func TestRedactCredentials_KeyValueInAnotherQueryParam(t *testing.T) {
	const text = `Post "https://provider.invalid/v1/chat?key=SYNTHQK0001&state=password=SYNTHKV0008&note=token:SYNTHKV0009": EOF`
	secrets := []string{"SYNTHQK0001", "SYNTHKV0008", "SYNTHKV0009"}

	outputs := map[string]string{
		"privacy": privacy.RedactCredentials(text, func(string) string { return "[redacted]" }),
		"attempt": routing.AttemptErrorMessage(errors.New(text)),
	}
	for name, got := range outputs {
		for _, secret := range secrets {
			if strings.Contains(got, secret) {
				t.Errorf("%s: %q survived:\n%s", name, secret, got)
			}
		}
		if !strings.Contains(got, "provider.invalid/v1/chat") {
			t.Errorf("%s: the host and path were lost:\n%s", name, got)
		}
	}
}

// The URL rules replace a sensitive value where it stands: every other
// parameter keeps its order and its bytes.
func TestRedactCredentials_OtherQueryParamsKeepTheirBytes(t *testing.T) {
	got := models.RedactCredentials(`GET https://provider.invalid/v1?z=1&key=SYNTHQK0001&a=b%20c&state=password=x: EOF`)
	want := `GET https://provider.invalid/v1?z=1&key=REDACTED&a=b%20c&state=password=x: EOF`
	if got != want {
		t.Errorf("got  %s\nwant %s", got, want)
	}
}
