package tdbwriter

import (
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
)

// applyAuth puts the API key on req as `Authorization: Bearer`, or nothing when
// no key is configured (a TrajectDB that runs without auth). APIKeyFile is read
// on every request, so a rotated mount applies without a restart.
//
// The key travels in this one header only. TrajectDB reads X-API-Key first, so
// a request carrying both would run as the key's role and skip the row filter
// of a project token (futureagi/tfc/utils/trajectdb_auth.py does the same).
func (w *Writer) applyAuth(req *http.Request) error {
	key := strings.TrimSpace(w.cfg.APIKey)
	if path := strings.TrimSpace(w.cfg.APIKeyFile); path != "" {
		raw, err := os.ReadFile(path)
		if err != nil {
			return fmt.Errorf("tdbwriter: failed to read api_key_file: %w", err)
		}
		if key = strings.TrimSpace(string(raw)); key == "" {
			return errors.New("tdbwriter: api_key_file is empty")
		}
	}
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	return nil
}
