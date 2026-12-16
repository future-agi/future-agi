package auth

import (
	"context"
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
}
