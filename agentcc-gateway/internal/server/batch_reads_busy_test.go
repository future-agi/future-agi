package server

import (
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/batch"
)

func TestABatchReadWithoutAPlaceTellsWhenToAskAgain(t *testing.T) {
	w := httptest.NewRecorder()
	writeCallerBatchLookupError(w, fmt.Errorf("%w: %w", batch.ErrStateUnavailable, batch.ErrReadsBusy))
	if w.Code != 503 || w.Header().Get("Retry-After") != "5" || !strings.Contains(w.Body.String(), `"batch_state_unavailable"`) {
		t.Errorf("answered %d, Retry-After %q: %s", w.Code, w.Header().Get("Retry-After"), w.Body)
	}
}
