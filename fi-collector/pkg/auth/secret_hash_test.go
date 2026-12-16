package auth

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

const (
	goldenPepper        = "golden-test-pepper-0123456789abcdef0123456789"
	goldenRetiredPepper = "local-dev-only-api-secret-pepper-replace-me"
	goldenSecret        = "my-user-secret-value-1234"
	goldenCurrentHash   = "hmac-sha256$4bf18b81$9a0d3abb1ab165cf8c6c6f9d826d961ab181898faa4326a51403fdb3a1f83236"
	goldenRetiredHash   = "hmac-sha256$8a8a999f$a79ed790c6c390d05e2d61d99a474b94c8123764fbb72cadf3651eab447c91ee"
)

func TestVerifyOrgApiSecret_GoldenVectorAndRetiredPepper(t *testing.T) {
	ok, err := verifyOrgApiSecret(goldenPepper, goldenRetiredPepper, "enc::gAAAAopaque", goldenCurrentHash, goldenSecret)
	if err != nil || !ok {
		t.Fatalf("expected Python-generated golden hash to verify, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret(goldenPepper, goldenRetiredPepper, "enc::gAAAAopaque", goldenRetiredHash, goldenSecret)
	if err != nil || !ok {
		t.Fatalf("expected retired-pepper golden hash to verify when retired pepper configured, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::gAAAAopaque", goldenRetiredHash, goldenSecret)
	if err != nil || ok {
		t.Fatalf("expected retired-pepper hash without retired pepper configured to fail, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::gAAAAopaque", goldenCurrentHash, goldenSecret+"x")
	if err != nil || ok {
		t.Fatalf("expected wrong secret to be rejected")
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::gAAAAopaque", goldenCurrentHash, "")
	if err != nil || ok {
		t.Fatalf("expected empty presented secret to be rejected")
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "legacy-plaintext", "", "legacy-plaintext")
	if err != nil || !ok {
		t.Fatalf("expected legacy plaintext row without hash to verify, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::unhashed-cipher", "", "enc::unhashed-cipher")
	if err != nil || ok {
		t.Fatalf("expected unhashed enc:: ciphertext to fail closed")
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::opaque", "hmac-sha256$short$"+strings.Repeat("a", 64), goldenSecret)
	if err != nil || ok {
		t.Fatalf("expected malformed pepper id length to fail closed")
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::opaque", "hmac-sha256$4bf18b81$"+strings.Repeat("A", 64), goldenSecret)
	if err != nil || ok {
		t.Fatalf("expected uppercase digest to fail strict hex validation")
	}
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::opaque", "s256$"+strings.Repeat("a", 32)+"$"+strings.Repeat("b", 64), goldenSecret)
	if err != nil || ok {
		t.Fatalf("expected legacy s256 scheme to fail closed")
	}
	if _, err := verifyOrgApiSecret("too-short-pepper", "", "legacy", "", "legacy"); err == nil {
		t.Fatalf("expected short FI_API_SECRET_PEPPER to return error")
	}
}

func TestPGResolverValidateKeyWithSealedAndLegacyRows(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()

	f := routingFixture{t: t, pool: pool}
	if _, err := pool.Exec(ctx, `
		ALTER TABLE accounts_orgapikey ALTER COLUMN secret_key TYPE text;
		ALTER TABLE accounts_orgapikey ADD COLUMN secret_key_hash varchar(128) NULL;
	`); err != nil {
		t.Fatalf("alter test table: %v", err)
	}

	orgID := uuid.NewString()
	wsID := f.workspace(orgID, true, true, false)
	userID := f.ensureActiveUser(orgID)
	sealedAPI := "sealed-" + uuid.NewString()
	retiredAPI := "retired-" + uuid.NewString()
	legacyAPI := "legacy-" + uuid.NewString()
	legacyPlain := "legacy-plain-secret"
	expiredAPI := "expired-" + uuid.NewString()
	damagedAPI := "damaged-" + uuid.NewString()

	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'sealed', $2, 'enc::gAAAAopaque-db-value', $3, $4, 'user', true, $5, $6, now(), now(), false)`,
		uuid.NewString(), sealedAPI, goldenCurrentHash, orgID, userID, wsID)
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'retired', $2, 'enc::gAAAAretired-db-value', $3, $4, 'user', true, $5, $6, now(), now(), false)`,
		uuid.NewString(), retiredAPI, goldenRetiredHash, orgID, userID, wsID)
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'legacy', $2, $3, NULL, $4, 'user', true, $5, $6, now(), now(), false)`,
		uuid.NewString(), legacyAPI, legacyPlain, orgID, userID, wsID)
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted, expires_at)
		VALUES ($1, 'expired', $2, 'enc::gAAAAexpired', $3, $4, 'user', true, $5, $6, now(), now(), false, $7)`,
		uuid.NewString(), expiredAPI, goldenCurrentHash, orgID, userID, wsID, time.Now().Add(-time.Hour))
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'damaged', $2, 'enc::corrupted-no-hash', NULL, $3, 'user', true, $4, $5, now(), now(), false)`,
		uuid.NewString(), damagedAPI, orgID, userID, wsID)

	matcher, err := newSecretMatcher(goldenPepper, goldenRetiredPepper)
	if err != nil {
		t.Fatalf("newSecretMatcher: %v", err)
	}

	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		resolver := routingResolver(pool, state)
		resolver.matcher = matcher

		res, err := resolver.ValidateKey(ctx, sealedAPI, goldenSecret)
		if err != nil || res == nil || res.OrgID != orgID || res.WorkspaceID != wsID {
			t.Fatalf("state=%v sealed ValidateKey = (%+v, %v)", state, res, err)
		}

		res, err = resolver.ValidateKey(ctx, retiredAPI, goldenSecret)
		if err != nil || res == nil || res.OrgID != orgID || res.WorkspaceID != wsID {
			t.Fatalf("state=%v retired ValidateKey = (%+v, %v)", state, res, err)
		}

		res, err = resolver.ValidateKey(ctx, sealedAPI, "enc::gAAAAopaque-db-value")
		if err != nil || res != nil {
			t.Fatalf("state=%v ciphertext submitted as secret must fail, got (%+v, %v)", state, res, err)
		}

		res, err = resolver.ValidateKey(ctx, legacyAPI, legacyPlain)
		if err != nil || res == nil || res.OrgID != orgID {
			t.Fatalf("state=%v legacy ValidateKey = (%+v, %v)", state, res, err)
		}

		res, err = resolver.ValidateKey(ctx, expiredAPI, "wrong-secret")
		if err != nil || res != nil {
			t.Fatalf("state=%v wrong secret on expired key must return nil, nil; got (%+v, %v)", state, res, err)
		}

		res, err = resolver.ValidateKey(ctx, expiredAPI, goldenSecret)
		if err != ErrKeyExpired {
			t.Fatalf("state=%v expired key with valid secret = %v, want ErrKeyExpired", state, err)
		}

		res, err = resolver.ValidateKey(ctx, damagedAPI, "enc::corrupted-no-hash")
		if err != nil || res != nil {
			t.Fatalf("state=%v damaged enc:: without hash must fail closed, got (%+v, %v)", state, res, err)
		}
	}

	emptyMatcher, err := newSecretMatcher("", "")
	if err != nil {
		t.Fatalf("newSecretMatcher empty: %v", err)
	}
	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		resolver := routingResolver(pool, state)
		resolver.matcher = emptyMatcher

		res, err := resolver.ValidateKey(ctx, legacyAPI, legacyPlain)
		if err != nil || res == nil || res.OrgID != orgID || res.WorkspaceID != wsID {
			t.Fatalf("empty pepper state=%v unhashed plaintext ValidateKey = (%+v, %v)", state, res, err)
		}
		res, err = resolver.ValidateKey(ctx, sealedAPI, goldenSecret)
		if err != nil || res != nil {
			t.Fatalf("empty pepper state=%v hashed row must fail closed, got (%+v, %v)", state, res, err)
		}
	}
}

func TestVerifyOrgApiSecret_LocalNoPepperVsExplicitPepper(t *testing.T) {
	const localPlain = "local-plain-secret-0123456789abcdef"

	// Unset peppers (ENV_TYPE=local without FI_API_SECRET_PEPPER): Django writes
	// no secret_key_hash and leaves plaintext, which Go accepts.
	ok, err := verifyOrgApiSecret("", "", localPlain, "", localPlain)
	if err != nil || !ok {
		t.Fatalf("expected unhashed local plaintext with empty peppers to verify, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret("", "", localPlain, "", localPlain+"x")
	if err != nil || ok {
		t.Fatalf("expected wrong secret on unhashed local plaintext to fail, ok=%v err=%v", ok, err)
	}
	// When the collector has no matching pepper id for a valid hash and the
	// row still holds unsealed plaintext, fall back to constant-time plaintext
	// comparison; wrong secrets and sealed enc:: rows still fail closed.
	ok, err = verifyOrgApiSecret("", "", localPlain, goldenCurrentHash, localPlain)
	if err != nil || !ok {
		t.Fatalf("expected unsealed plaintext fallback with empty peppers to verify, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret(goldenRetiredPepper, "", localPlain, goldenCurrentHash, localPlain)
	if err != nil || !ok {
		t.Fatalf("expected unsealed plaintext fallback with non-matching pepper id to verify, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret("", "", localPlain, goldenCurrentHash, localPlain+"x")
	if err != nil || ok {
		t.Fatalf("expected wrong secret on plaintext fallback to fail, ok=%v err=%v", ok, err)
	}
	ok, err = verifyOrgApiSecret("", "", "enc::gAAAAopaque", goldenCurrentHash, goldenSecret)
	if err != nil || ok {
		t.Fatalf("expected sealed row with unknown pepper id to fail closed, ok=%v err=%v", ok, err)
	}
	// When the collector DOES have a matching pepper id, only the hash verifies
	// (stale plaintext in secret_key is ignored).
	ok, err = verifyOrgApiSecret(goldenPepper, "", "stale-plain", goldenCurrentHash, "stale-plain")
	if err != nil || ok {
		t.Fatalf("expected matching pepper id to ignore stale plaintext, ok=%v err=%v", ok, err)
	}
	// Explicit matching pepper verifies the sealed/hashed row.
	ok, err = verifyOrgApiSecret(goldenPepper, "", "enc::gAAAAopaque", goldenCurrentHash, goldenSecret)
	if err != nil || !ok {
		t.Fatalf("expected explicit matching pepper to verify, ok=%v err=%v", ok, err)
	}
}

func findDjangoTestPython(t *testing.T) string {
	t.Helper()
	wd, err := os.Getwd() // .../fi-collector/pkg/auth
	if err != nil {
		return ""
	}
	candidate := filepath.Join(wd, "..", "..", "..", "futureagi", ".venv", "bin", "python")
	if abs, err := filepath.Abs(candidate); err == nil {
		if _, err := os.Stat(abs); err == nil {
			return abs
		}
	}
	return ""
}

func TestCrossSide_DjangoApiSecretsAndCollectorParity(t *testing.T) {
	py := findDjangoTestPython(t)
	if py == "" {
		t.Skip("futureagi venv python not found — skipping live Python-to-Go parity check")
	}
	wd, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	backendDir := filepath.Clean(filepath.Join(wd, "..", "..", "..", "futureagi"))

	const pyScript = `
import json, os, sys
from types import SimpleNamespace
from cryptography.fernet import Fernet

os.environ["DJANGO_SETTINGS_MODULE"] = "tfc.settings.settings"
os.environ["ENV_TYPE"] = sys.argv[1]
os.environ["FI_API_SECRET_PEPPER"] = sys.argv[2]
os.environ["FI_API_SECRET_PEPPERS_RETIRED"] = ""
os.environ["INTEGRATION_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["INTEGRATION_ENCRYPTION_KEY_EPHEMERAL"] = "false"

import django
django.setup()
from django.conf import settings
settings.ENV_TYPE = sys.argv[1]
settings.API_SECRET_PEPPER = sys.argv[2]
settings.API_SECRET_PEPPERS_RETIRED = ""
settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

from accounts.services.org_api_key_secret import encrypt_secret_key, sync_secret_key_hash_and_hint
obj = SimpleNamespace(secret_key=sys.argv[3], secret_key_hash=None, secret_key_hint=None)
sync_secret_key_hash_and_hint(obj)
stored_secret = encrypt_secret_key(obj.secret_key)
print("CROSS_SIDE_JSON:" + json.dumps({"secret": stored_secret or "", "hash": obj.secret_key_hash or ""}))
`

	runPyCase := func(envType, pepper, secret string) (string, string) {
		t.Helper()
		cmd := exec.Command(py, "-c", pyScript, envType, pepper, secret)
		cmd.Dir = backendDir
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("python helper (%s, pepper_set=%v) failed: %v\n%s", envType, pepper != "", err, string(out))
		}
		for _, line := range strings.Split(string(out), "\n") {
			if payload, ok := strings.CutPrefix(strings.TrimSpace(line), "CROSS_SIDE_JSON:"); ok {
				var res struct {
					Secret string `json:"secret"`
					Hash   string `json:"hash"`
				}
				if err := json.Unmarshal([]byte(payload), &res); err != nil {
					t.Fatalf("decode python json %q: %v", payload, err)
				}
				return res.Secret, res.Hash
			}
		}
		t.Fatalf("missing CROSS_SIDE_JSON marker in python output: %q", string(out))
		return "", ""
	}

	const crossSecret = "cross-side-secret-value-0123456789abcdef"

	// 1. ENV_TYPE=local without FI_API_SECRET_PEPPER: Django keeps plaintext and
	// writes no hash, so collector with empty peppers accepts it.
	localSecret, localHash := runPyCase("local", "", crossSecret)
	if localSecret != crossSecret || localHash != "" {
		t.Fatalf("ENV_TYPE=local without pepper must leave plaintext and empty hash, got secret=%q hash=%q", localSecret, localHash)
	}
	if ok, err := verifyOrgApiSecret("", "", localSecret, localHash, crossSecret); err != nil || !ok {
		t.Fatalf("collector empty pepper failed on Django local no-pepper row: ok=%v err=%v", ok, err)
	}

	// 2. ENV_TYPE=local with explicit FI_API_SECRET_PEPPER: Django seals secret
	// and writes hmac-sha256$, which collector verifies under the same pepper
	// and rejects under empty/wrong peppers.
	sealedSecret, sealedHash := runPyCase("local", goldenPepper, crossSecret)
	if !strings.HasPrefix(sealedSecret, encryptedSecretPrefix) || !strings.HasPrefix(sealedHash, "hmac-sha256$") {
		t.Fatalf("ENV_TYPE=local with explicit pepper must seal and hash, got secret=%q hash=%q", sealedSecret, sealedHash)
	}
	if ok, err := verifyOrgApiSecret(goldenPepper, "", sealedSecret, sealedHash, crossSecret); err != nil || !ok {
		t.Fatalf("collector matching pepper failed on Django sealed row: ok=%v err=%v", ok, err)
	}
	if ok, err := verifyOrgApiSecret("", "", sealedSecret, sealedHash, crossSecret); err != nil || ok {
		t.Fatalf("collector empty pepper must fail closed on sealed/hashed row, ok=%v err=%v", ok, err)
	}
}
