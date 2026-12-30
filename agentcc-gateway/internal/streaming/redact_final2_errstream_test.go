package streaming

// SSEWriter.WriteError is the in-band error event of an OpenAI-format stream
// that has started. A provider's stream error is a struct literal whose type,
// code and metadata are the upstream's own text; a URL credential in any of
// them must not be written, as models.WriteError writes none. An error without
// one is written byte for byte as before.

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

var rf2esURLs = []struct{ name, url string }{
	{"query key", "https://provider.invalid/x?key=SYNTHKEYsw0001"},
	{"query sig", "https://provider.invalid/blob?sv=1&sig=SYNTHSIGsw0002"},
	{"query api_key", "https://provider.invalid/v1?api_key=SYNTHAPIKEYsw0003"},
	{"query access_token", "https://provider.invalid/v1?access_token=SYNTHATsw0004"},
	{"userinfo user and password", "https://svc:SYNTHPWsw0005@provider.invalid/x"},
	{"userinfo token only", "https://SYNTHUTsw0006@provider.invalid/x"},
	{"query with a bad escape", "https://provider.invalid/x?key=SYNTHBEsw0007&q=%zz"},
}

func rf2esWrite(t *testing.T, apiErr *models.APIError) string {
	t.Helper()
	rec := httptest.NewRecorder()
	if err := NewSSEWriter(rec, Stream{}).WriteError(apiErr); err != nil {
		t.Fatal(err)
	}
	return rec.Body.String()
}

// rf2esLegacyFrame is the event WriteError wrote before: every field as given.
func rf2esLegacyFrame(t *testing.T, apiErr *models.APIError) string {
	t.Helper()
	data, err := json.Marshal(models.ErrorResponse{Error: models.ErrorDetail{
		Message: apiErr.Message, Type: apiErr.Type, Code: apiErr.Code, Metadata: apiErr.Metadata,
	}})
	if err != nil {
		t.Fatal(err)
	}
	return "data: " + string(data) + "\n\n"
}

func TestRedactFinal2ErrStreamSSEWriterErrorFields(t *testing.T) {
	for _, c := range rf2esURLs {
		t.Run(c.name, func(t *testing.T) {
			got := rf2esWrite(t, &models.APIError{
				Type: "upstream_error (" + c.url + ")", Code: "provider_" + c.url, Message: "boom",
				Metadata: map[string]any{"provider_type": c.url, "provider_code": c.url, "error_class": "upstream_5xx"},
			})
			if strings.Contains(got, "SYNTH") {
				t.Fatalf("the credential was written:\n%s", got)
			}
			want := rf2esLegacyFrame(t, &models.APIError{
				Type: models.RedactCredentials("upstream_error (" + c.url + ")"), Code: models.RedactCredentials("provider_" + c.url), Message: "boom",
				Metadata: map[string]any{"provider_type": models.RedactCredentials(c.url), "provider_code": models.RedactCredentials(c.url), "error_class": "upstream_5xx"},
			})
			if got != want {
				t.Errorf("event\n  got  %q\n  want %q", got, want)
			}
		})
	}
	for _, control := range []*models.APIError{
		{Type: "upstream_error", Code: "provider_overloaded_error", Message: "boom", Metadata: map[string]any{"error_class": "upstream_5xx"}},
		{Type: "server_error", Code: "stream_error", Message: "see https://provider.invalid/docs?lang=en"},
		{Type: "upstream_error", Code: "provider_https://provider.invalid/x/overloaded", Message: "m", Metadata: map[string]string{"provider_code": "429"}},
	} {
		t.Run("control "+control.Code, func(t *testing.T) {
			if got, want := rf2esWrite(t, control), rf2esLegacyFrame(t, control); got != want {
				t.Errorf("control changed:\n  got  %q\n  want %q", got, want)
			}
		})
	}
}
