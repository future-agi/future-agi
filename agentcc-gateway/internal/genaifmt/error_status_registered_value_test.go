package genaifmt

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// statusRegisteredValue is registered by the test in this file and by no
// other test. It has no shape the credential patterns know, so only its
// registration removes it. Registration is process-wide and has no undo; the
// value appears in no other test's text.
const statusRegisteredValue = "genaistatusregistered9e8d7c6b5a"

// WriteError given a status that quotes a registered value, as a caller
// passing on an upstream's own status does: the body holds none of the value,
// and the status's text around it and the message are kept.
func TestWriteErrorStatusOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(statusRegisteredValue)
	w := httptest.NewRecorder()

	WriteError(w, http.StatusBadRequest, "INVALID_ARGUMENT "+statusRegisteredValue, "the request was rejected")

	body := w.Body.String()
	if strings.Contains(body, statusRegisteredValue) {
		t.Errorf("the body holds the registered value:\n%s", body)
	}
	if !strings.Contains(body, `"status":"INVALID_ARGUMENT `) || !strings.Contains(body, "the request was rejected") {
		t.Errorf("the body lost the text around the value:\n%s", body)
	}
}
