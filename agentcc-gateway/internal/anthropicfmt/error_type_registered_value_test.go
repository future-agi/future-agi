package anthropicfmt

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// typeRegisteredValue is registered by the test in this file and by no other
// test. It has no shape the credential patterns know, so only its
// registration removes it. Registration is process-wide and has no undo; the
// value appears in no other test's text.
const typeRegisteredValue = "anthropictyperegistered3c2b1a0f"

// WriteError given an error type that quotes a registered value, as a caller
// passing on an upstream's own type does: the body holds none of the value,
// and the type's text around it and the message are kept.
func TestWriteErrorTypeOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(typeRegisteredValue)
	w := httptest.NewRecorder()

	WriteError(w, http.StatusBadRequest, "invalid_request_error "+typeRegisteredValue, "the request was rejected")

	body := w.Body.String()
	if strings.Contains(body, typeRegisteredValue) {
		t.Errorf("the body holds the registered value:\n%s", body)
	}
	if !strings.Contains(body, `"type":"invalid_request_error `) || !strings.Contains(body, "the request was rejected") {
		t.Errorf("the body lost the text around the value:\n%s", body)
	}
}
