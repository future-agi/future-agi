package anthropicfmt

// An error without provider attribution leaves in Anthropic's format through
// apiErrorResponse: WriteAPIError's unattributed branch and StreamErrorEvent,
// the translated stream's error event. Its code can be the upstream's own text
// ("provider_" + its error type or status); a URL credential in it must not be
// written. The type is Anthropic's, chosen by status, and every other byte is
// as before; an error without a credential is written exactly as before.

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func rf2esUnattributed(code string) *models.APIError {
	return &models.APIError{Status: http.StatusBadGateway, Type: models.ErrTypeUpstream, Code: code, Message: "boom"}
}

func TestRedactFinal2ErrStreamUnattributedCode(t *testing.T) {
	for _, c := range efCredentialURLs {
		t.Run(c.name, func(t *testing.T) {
			code := "provider_" + c.url
			wantCode := "provider_" + models.RedactCredentials(c.url)
			want := StreamErrorEvent(rf2esUnattributed(wantCode))

			event := StreamErrorEvent(rf2esUnattributed(code))
			if strings.Contains(string(event), "SYNTH") {
				t.Errorf("stream error event holds the credential:\n%s", event)
			}
			if string(event) != string(want) {
				t.Errorf("stream error event\n  got  %q\n  want %q", event, want)
			}

			rec := httptest.NewRecorder()
			WriteAPIError(rec, rf2esUnattributed(code))
			wantRec := httptest.NewRecorder()
			WriteAPIError(wantRec, rf2esUnattributed(wantCode))
			if strings.Contains(rec.Body.String(), "SYNTH") {
				t.Errorf("error body holds the credential:\n%s", rec.Body.String())
			}
			if rec.Code != wantRec.Code || rec.Body.String() != wantRec.Body.String() {
				t.Errorf("error body %d %q, want %d %q", rec.Code, rec.Body.String(), wantRec.Code, wantRec.Body.String())
			}
		})
	}
	for _, code := range []string{"provider_overloaded_error", "provider_https://provider.invalid/x/overloaded", "content_blocked", ""} {
		t.Run("control "+code, func(t *testing.T) {
			got := string(StreamErrorEvent(rf2esUnattributed(code)))
			want := "event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"boom\""
			if code != "" {
				want += ",\"code\":\"" + code + "\""
			}
			want += "}}\n\n"
			if got != want {
				t.Errorf("control changed:\n  got  %q\n  want %q", got, want)
			}
		})
	}
}
