package async

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Class (vii): a job error's param is redacted as its metadata is.
func TestRedactFixFwd_JobErrorParam(t *testing.T) {
	p := "https://h.invalid/v1/x?key=SYNTHJPRM01"
	in := &models.APIError{Status: 400, Type: "invalid_request_error", Code: "invalid_value", Message: "bad", Param: &p}
	got := redactedResponseError(in)
	if got.Param == nil || strings.Contains(*got.Param, "SYNTH") || *got.Param != "https://h.invalid/v1/x?key=REDACTED" {
		t.Errorf("param %v", got.Param)
	}
	if p != "https://h.invalid/v1/x?key=SYNTHJPRM01" || in.Param != &p {
		t.Error("the stored error was modified")
	}
	c := "messages[0].content"
	if got := redactedResponseError(&models.APIError{Param: &c}); got.Param == nil || *got.Param != c {
		t.Errorf("a param with no credential changed: %v", got.Param)
	}
}
