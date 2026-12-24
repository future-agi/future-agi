package async

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A job says whether it was sent to a model, so a refusal before the call is
// not read as the provider's failure.
func TestJobContextRecordsDispatch(t *testing.T) {
	w := &Worker{maxJobTimeout: time.Minute}
	ctx, cancel := w.jobContext(nil)
	defer cancel()
	if !models.NotDispatched(ctx) {
		t.Fatal("a new job reads as sent to a model")
	}
	models.MarkDispatched(ctx)
	if models.NotDispatched(ctx) {
		t.Fatal("a job sent to a model reads as not sent")
	}
}
