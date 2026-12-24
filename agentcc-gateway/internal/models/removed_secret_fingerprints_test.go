package models

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

func TestAPIErrorRemovedSecretFingerprintsMatchRequestSecrets(t *testing.T) {
	orgKey := "org-own-provider-key&value-" + strings.Repeat("7", 16)
	orgKeyEscaped := strings.ReplaceAll(orgKey, "&", `\u0026`)
	orgKeyPercent := strings.ReplaceAll(orgKey, "&", "%26")
	otherKey := "other-org-provider-key-" + strings.Repeat("9", 16)

	for _, tc := range []struct {
		name      string
		rawText   string
		removed   []string
		recorded  []string
		wantMatch bool
	}{
		{
			name:      "raw own key matches recorded request secret",
			rawText:   "key " + orgKey + " rejected",
			removed:   []string{orgKey},
			recorded:  []string{orgKey},
			wantMatch: true,
		},
		{
			name:      "JSON-escaped own key matches recorded request secret",
			rawText:   `{"error":{"message":"key ` + orgKeyEscaped + ` rejected"}}`,
			removed:   []string{orgKey},
			recorded:  []string{orgKey},
			wantMatch: true,
		},
		{
			name:      "percent-encoded own key matches recorded request secret",
			rawText:   "https://upstream.test/?key=" + orgKeyPercent,
			removed:   []string{orgKey},
			recorded:  []string{orgKey},
			wantMatch: true,
		},
		{
			name:      "clean error text records no fingerprint",
			rawText:   "upstream error without key",
			removed:   []string{orgKey},
			recorded:  []string{orgKey},
			wantMatch: false,
		},
		{
			name:      "removed key not recorded on request does not match",
			rawText:   "key " + orgKey + " rejected",
			removed:   []string{orgKey},
			recorded:  []string{otherKey},
			wantMatch: false,
		},
		{
			name:      "short secret below minSecretLen is ignored",
			rawText:   "key short rejected",
			removed:   []string{"short"},
			recorded:  []string{"short"},
			wantMatch: false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			apiErr := &APIError{
				Status:  http.StatusBadRequest,
				Type:    ErrTypeInvalidRequest,
				Code:    "invalid_api_key",
				Message: "key REDACTED rejected",
			}
			apiErr.RecordRemovedSecrets(tc.rawText, tc.removed...)

			rc := &RequestContext{}
			rc.AddLogSecrets(tc.recorded...)

			if got := rc.MatchesRemovedSecrets(apiErr); got != tc.wantMatch {
				t.Errorf("MatchesRemovedSecrets() = %v, want %v", got, tc.wantMatch)
			}
		})
	}
}

func TestAPIErrorRemovedSecretFingerprintsNotSerialized(t *testing.T) {
	orgKey := "org-own-provider-key-json-" + strings.Repeat("3", 16)
	apiErr := &APIError{
		Status:  http.StatusBadRequest,
		Type:    ErrTypeInvalidRequest,
		Message: "key REDACTED rejected",
	}
	apiErr.RecordRemovedSecrets("key "+orgKey+" rejected", orgKey)

	raw, err := json.Marshal(apiErr)
	if err != nil {
		t.Fatalf("marshal APIError: %v", err)
	}
	if strings.Contains(string(raw), orgKey) || strings.Contains(string(raw), "removedSecretFingerprints") {
		t.Fatalf("marshaled APIError exposed fingerprint state: %s", string(raw))
	}
}

func TestRequestContextRemovedErrorSecretsLifecycle(t *testing.T) {
	orgKey := "org-own-native-key-" + strings.Repeat("4", 16)
	rc := &RequestContext{}
	rc.AddLogSecrets(orgKey)
	ctx := WithRequestContext(context.Background(), rc)

	SetRemovedErrorSecrets(ctx, "invalid key "+orgKey, orgKey)
	if !rc.MatchesRemovedErrorSecrets() {
		t.Fatal("expected MatchesRemovedErrorSecrets to be true after recording matching key")
	}

	// A subsequent clean error replaces earlier attempt fingerprints.
	SetRemovedErrorSecrets(ctx, "plain error without key", orgKey)
	if rc.MatchesRemovedErrorSecrets() {
		t.Fatal("expected MatchesRemovedErrorSecrets to be false after clean error replaced fingerprints")
	}

	// Release clears both logSecrets and removedSecretFingerprints.
	SetRemovedErrorSecrets(ctx, "invalid key "+orgKey, orgKey)
	rc.Release()
	if rc.MatchesRemovedErrorSecrets() {
		t.Fatal("expected MatchesRemovedErrorSecrets to be false after Release")
	}
}
