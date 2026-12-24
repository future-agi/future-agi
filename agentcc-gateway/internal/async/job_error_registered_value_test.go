package async

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// asyncRegisteredValue is a value registered with the server that a provider's
// error type and code quote. It has no credential shape, so only the exact
// removal of registered values takes it out.
const asyncRegisteredValue = "async-job-registered-value-4b7d1e9c"

// A job error's type and code, as GET /v1/async/{id} returns them, lose a value
// registered with the server, both where the worker records the error and where
// the store answers with it. The stored error is not modified.
func TestJobErrorTypeAndCodeOmitRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(asyncRegisteredValue)
	in := &models.APIError{
		Status:  502,
		Type:    "upstream_" + asyncRegisteredValue,
		Code:    "code_" + asyncRegisteredValue,
		Message: "provider failed",
	}

	for name, got := range map[string]*models.APIError{
		"worker": redactedJobError(context.Background(), in),
		"store":  redactedResponseError(in),
	} {
		if strings.Contains(got.Type, asyncRegisteredValue) || strings.Contains(got.Code, asyncRegisteredValue) {
			t.Errorf("%s: type %q, code %q; want the registered value removed", name, got.Type, got.Code)
		}
	}
	if !strings.Contains(in.Type, asyncRegisteredValue) || !strings.Contains(in.Code, asyncRegisteredValue) {
		t.Error("the stored error was modified")
	}
}
