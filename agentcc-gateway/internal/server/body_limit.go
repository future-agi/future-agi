package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	maxAdminSmallBodyBytes = 64 << 10 // 64 KiB (credits, key rotation)
	maxAdminKeyBodyBytes   = 1 << 20  // 1 MiB (create/update key)
	maxAdminOrgBodyBytes   = 4 << 20  // 4 MiB (single org config, mcp test)
	maxAdminBulkBodyBytes  = 16 << 20 // 16 MiB (bulk org configs)
)

// decodeBoundedJSON wraps r.Body with http.MaxBytesReader and decodes a single
// JSON object into dst. It reports tooLarge=true when the body exceeds maxBytes.
func decodeBoundedJSON(w http.ResponseWriter, r *http.Request, maxBytes int64, dst any, disallowUnknown bool) (bool, error) {
	if maxBytes <= 0 {
		maxBytes = maxAdminOrgBodyBytes
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxBytes)
	dec := json.NewDecoder(r.Body)
	if disallowUnknown {
		dec.DisallowUnknownFields()
	}
	if err := dec.Decode(dst); err != nil {
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			return true, err
		}
		return false, err
	}
	return false, nil
}

func errRequestTooLarge(maxBytes int64) *models.APIError {
	return &models.APIError{
		Status:  http.StatusRequestEntityTooLarge,
		Type:    models.ErrTypeInvalidRequest,
		Code:    "request_too_large",
		Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", maxBytes),
	}
}
