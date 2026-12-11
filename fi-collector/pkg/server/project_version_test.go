package server

import (
	"net/http"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"google.golang.org/grpc/codes"
)

// A request over the new project versions cap is refused as retryable, like
// one over the new projects cap.
func TestTooManyNewProjectVersionsIsRetryable(t *testing.T) {
	rej := projectPreparationRejection(auth.ErrTooManyNewProjectVersions)
	if rej != rejectNewProjectVersions {
		t.Fatalf("rejection = %+v, want rejectNewProjectVersions", rej)
	}
	if rej.httpStatus() != http.StatusServiceUnavailable || rej.grpcCode() != codes.Unavailable {
		t.Errorf("status %d / %v, want 503 / Unavailable", rej.httpStatus(), rej.grpcCode())
	}
}
