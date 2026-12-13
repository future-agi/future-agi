package auth

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"time"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
)

// keySyncHTTPClient is a shared, reusable HTTP client for key sync.
var keySyncHTTPClient = &http.Client{Timeout: 15 * time.Second}

// SyncKeysFromControlPlane fetches all active API key hashes from the Django
// control plane and loads them into the KeyStore. A failure leaves the store
// as it was (config.yaml seed keys only, on a fresh start) and is returned for
// the caller to log.
func SyncKeysFromControlPlane(ctx context.Context, baseURL, adminToken string, ks *KeyStore) error {
	if baseURL == "" {
		slog.Info("key sync skipped: no control plane URL configured")
		return nil
	}

	endpoint := baseURL + "/agentcc/api-keys/bulk/"
	snapshotSeq := ks.BeginSync()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return fmt.Errorf("building key sync request: %w", err)
	}
	if adminToken != "" {
		req.Header.Set("Authorization", "Bearer "+adminToken)
	}

	resp, err := keySyncHTTPClient.Do(req)
	if err != nil {
		return fmt.Errorf("key sync unreachable: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return fmt.Errorf("key sync returned status %d from %s: %s", resp.StatusCode, endpoint, body)
	}

	// Django response format: {"status": true, "result": [...]}. Fields the
	// gateway does not know are ignored: refusing them would leave an older
	// gateway with no synced keys behind a newer control plane.
	var envelope struct {
		Status bool                      `json:"status"`
		Result []*gatewayadmin.SyncedKey `json:"result"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 10<<20)).Decode(&envelope); err != nil {
		return fmt.Errorf("parsing key sync response: %w", err)
	}

	if !envelope.Status {
		return fmt.Errorf("key sync: status=false")
	}
	if envelope.Result == nil {
		return fmt.Errorf("key sync: missing result list")
	}

	// A malformed key is left out rather than failing the sync: it could not
	// authenticate anyway, and every other key would go with it. If every row
	// in a non-empty snapshot fails validation, treat the response as invalid
	// and preserve the last good store rather than mistaking it for an
	// authoritative empty snapshot.
	keys := make([]SyncedKey, 0, len(envelope.Result))
	rejected := 0
	for i, k := range envelope.Result {
		key, err := SyncedKeyFromContract(k)
		if err != nil {
			rejected++
			slog.Warn("key sync: leaving out a malformed key", "index", i, "error", err)
			continue
		}
		keys = append(keys, key)
	}

	if len(envelope.Result) > 0 && len(keys) == 0 {
		slog.Error("key sync: all received keys failed contract validation, keeping last good store",
			"keys_received", len(envelope.Result),
			"keys_rejected", rejected,
		)
		return fmt.Errorf("key sync: all %d keys failed contract validation", len(envelope.Result))
	}

	if len(envelope.Result) == 0 {
		slog.Info("key sync: control plane returned authoritative empty key set",
			"url", endpoint,
		)
	}

	loaded := ks.SyncAuthoritative(keys, snapshotSeq)
	slog.Info("key sync from control plane completed",
		"keys_received", len(envelope.Result),
		"keys_rejected", rejected,
		"keys_synced", loaded,
	)
	return nil
}
