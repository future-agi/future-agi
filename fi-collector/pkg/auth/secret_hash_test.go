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
	// A hashed row with an unknown or unconfigured pepper id must fail closed
	// even when secret_key still holds unsealed plaintext (matching Django's
	// verify_org_api_key_secret).
	for _, tc := range []struct {
		name       string
		configured string
		retired    string
		rowSecret  string
		presented  string
	}{
		{"empty_peppers_plaintext_row", "", "", localPlain, localPlain},
		{"empty_peppers_true_secret", "", "", goldenSecret, goldenSecret},
		{"unrelated_pepper_plaintext_row", goldenRetiredPepper, "", localPlain, localPlain},
		{"unrelated_pepper_true_secret", goldenRetiredPepper, "", goldenSecret, goldenSecret},
		{"empty_peppers_wrong_secret", "", "", localPlain, localPlain + "x"},
		{"empty_peppers_sealed_row", "", "", "enc::gAAAAopaque", goldenSecret},
	} {
		ok, err = verifyOrgApiSecret(tc.configured, tc.retired, tc.rowSecret, goldenCurrentHash, tc.presented)
		if err != nil || ok {
			t.Fatalf("%s: expected hashed row with unknown pepper id to fail closed, ok=%v err=%v", tc.name, ok, err)
		}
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

	// 3. Cross-side parity matrix across Django write modes (including hashed rows
	// whose secret_key remains unsealed plaintext under an ephemeral Fernet key)
	// and verifier pepper configs (including unknown pepper ids).
	const unrelatedPepper = "unrelated-cross-side-pepper-0123456789abcdef"
	const parityScript = `
import json, os, sys
from types import SimpleNamespace
from cryptography.fernet import Fernet

os.environ["DJANGO_SETTINGS_MODULE"] = "tfc.settings.settings"
os.environ["ENV_TYPE"] = "local"
os.environ["FI_API_SECRET_PEPPER"] = sys.argv[1]
os.environ["FI_API_SECRET_PEPPERS_RETIRED"] = ""
os.environ["INTEGRATION_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["INTEGRATION_ENCRYPTION_KEY_EPHEMERAL"] = "false"

import django
django.setup()
from django.conf import settings
from accounts import api_secrets
from accounts.services.org_api_key_secret import (
    encrypt_secret_key,
    sync_secret_key_hash_and_hint,
    verify_org_api_key_secret,
)

p1, p2, p3, secret = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def make_row(name, env_type, pepper, ephemeral):
    settings.ENV_TYPE = env_type
    settings.API_SECRET_PEPPER = pepper
    settings.API_SECRET_PEPPERS_RETIRED = ""
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = ephemeral
    api_secrets._resolve_peppers.cache_clear()
    obj = SimpleNamespace(secret_key=secret, secret_key_hash=None, secret_key_hint=None)
    sync_secret_key_hash_and_hint(obj)
    stored = encrypt_secret_key(obj.secret_key)
    return {"name": name, "secret": stored or "", "hash": obj.secret_key_hash or ""}

rows = [
    make_row("local_no_pepper_persistent", "local", "", False),
    make_row("local_pepper_persistent", "local", p1, False),
    make_row("local_pepper_ephemeral_plaintext", "local", p1, True),
    make_row("prod_retired_pepper_persistent", "production", p2, False),
    make_row("prod_retired_pepper_ephemeral_plaintext", "production", p2, True),
    {"name": "crafted_unknown_pid_plaintext", "secret": secret, "hash": "hmac-sha256$deadbeef$" + ("0" * 64)},
    {"name": "crafted_known_pid_zero_digest_plaintext", "secret": secret, "hash": "hmac-sha256$4bf18b81$" + ("0" * 64)},
    {"name": "crafted_known_pid_wrong_digest_plaintext", "secret": secret, "hash": "hmac-sha256$4bf18b81$" + ("a" * 64)},
    {"name": "crafted_malformed_hash_plaintext", "secret": secret, "hash": "malformed-hash"},
    {"name": "crafted_legacy_s256_plaintext", "secret": secret, "hash": "s256$" + ("a" * 32) + "$" + ("b" * 64)},
    {"name": "crafted_damaged_enc_no_hash", "secret": "enc::corrupted", "hash": ""},
    {"name": "crafted_empty_no_hash", "secret": "", "hash": ""},
]

configs = [
    ("current_only", p1, ""),
    ("current_and_retired", p1, p2),
    ("rotated_without_retired", p2, ""),
    ("unrelated_pepper", p3, ""),
    ("no_pepper", "", ""),
]

cases = []
for row in rows:
    candidates = [secret, secret + "-wrong", row["secret"], row["hash"], ""]
    row_obj = SimpleNamespace(secret_key=row["secret"], secret_key_hash=row["hash"] or None)
    for cfg_name, cfg_p, cfg_r in configs:
        settings.API_SECRET_PEPPER = cfg_p
        settings.API_SECRET_PEPPERS_RETIRED = cfg_r
        api_secrets._resolve_peppers.cache_clear()
        for idx, cand in enumerate(candidates):
            cases.append({
                "row": row["name"],
                "secret": row["secret"],
                "hash": row["hash"],
                "cfg": cfg_name,
                "cfg_p": cfg_p,
                "cfg_r": cfg_r,
                "cand_idx": idx,
                "cand": cand,
                "django_ok": bool(verify_org_api_key_secret(row_obj, cand)),
            })

print("PARITY_MATRIX_JSON:" + json.dumps({"rows": rows, "cases": cases}))
`
	cmd := exec.Command(py, "-c", parityScript, goldenPepper, goldenRetiredPepper, unrelatedPepper, crossSecret)
	cmd.Dir = backendDir
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("python parity matrix helper failed: %v\n%s", err, string(out))
	}
	var matrix struct {
		Rows []struct {
			Name   string `json:"name"`
			Secret string `json:"secret"`
			Hash   string `json:"hash"`
		} `json:"rows"`
		Cases []struct {
			Row      string `json:"row"`
			Secret   string `json:"secret"`
			Hash     string `json:"hash"`
			Cfg      string `json:"cfg"`
			CfgP     string `json:"cfg_p"`
			CfgR     string `json:"cfg_r"`
			CandIdx  int    `json:"cand_idx"`
			Cand     string `json:"cand"`
			DjangoOK bool   `json:"django_ok"`
		} `json:"cases"`
	}
	foundMatrix := false
	for _, line := range strings.Split(string(out), "\n") {
		if payload, ok := strings.CutPrefix(strings.TrimSpace(line), "PARITY_MATRIX_JSON:"); ok {
			if err := json.Unmarshal([]byte(payload), &matrix); err != nil {
				t.Fatalf("decode parity matrix json: %v", err)
			}
			foundMatrix = true
			break
		}
	}
	if !foundMatrix || len(matrix.Cases) == 0 {
		t.Fatalf("missing PARITY_MATRIX_JSON marker in output: %q", string(out))
	}

	sawEphemeralPlaintextHashed := false
	for _, r := range matrix.Rows {
		if r.Name == "local_pepper_ephemeral_plaintext" {
			if r.Secret != crossSecret || !strings.HasPrefix(r.Hash, "hmac-sha256$") {
				t.Fatalf("expected plaintext + hmac-sha256$ row under ephemeral Fernet key, got secret=%q hash=%q", r.Secret, r.Hash)
			}
			sawEphemeralPlaintextHashed = true
		}
	}
	if !sawEphemeralPlaintextHashed {
		t.Fatalf("missing local_pepper_ephemeral_plaintext row")
	}

	for _, tc := range matrix.Cases {
		goOK, err := verifyOrgApiSecret(tc.CfgP, tc.CfgR, tc.Secret, tc.Hash, tc.Cand)
		if err != nil {
			t.Fatalf("row=%s cfg=%s cand_idx=%d: unexpected error: %v", tc.Row, tc.Cfg, tc.CandIdx, err)
		}
		if goOK != tc.DjangoOK {
			t.Fatalf("parity mismatch row=%s cfg=%s cand_idx=%d: go=%v django=%v", tc.Row, tc.Cfg, tc.CandIdx, goOK, tc.DjangoOK)
		}
		if tc.Row == "local_pepper_ephemeral_plaintext" && tc.CandIdx == 0 &&
			(tc.Cfg == "rotated_without_retired" || tc.Cfg == "unrelated_pepper" || tc.Cfg == "no_pepper") && goOK {
			t.Fatalf("row=%s cfg=%s must refuse unknown pepper id even when plaintext present", tc.Row, tc.Cfg)
		}
	}
}
