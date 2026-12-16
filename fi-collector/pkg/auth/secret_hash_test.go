package auth

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

func makeTestSecretHash(saltHex, secret string) string {
	sum := sha256.Sum256([]byte(secretHashDomain + saltHex + ":" + secret))
	return "s256$" + saltHex + "$" + hex.EncodeToString(sum[:])
}

func TestVerifyOrgApiSecret(t *testing.T) {
	salt := "0123456789abcdef0123456789abcdef"
	secret := "my-user-secret-value-1234"
	hash := makeTestSecretHash(salt, secret)

	if !verifyOrgApiSecret("enc::gAAAAopaque", hash, secret) {
		t.Fatal("expected sealed hash row to verify matching secret")
	}
	if verifyOrgApiSecret("enc::gAAAAopaque", hash, secret+"x") {
		t.Fatal("expected wrong secret to be rejected")
	}
	if verifyOrgApiSecret("enc::gAAAAopaque", hash, "") {
		t.Fatal("expected empty presented secret to be rejected")
	}
	if verifyOrgApiSecret("legacy-plaintext", "", "legacy-plaintext") {
		// OK
	} else {
		t.Fatal("expected legacy plaintext row without hash to verify")
	}
	if verifyOrgApiSecret("enc::unhashed-cipher", "", "enc::unhashed-cipher") {
		t.Fatal("expected unhashed enc:: ciphertext to fail closed")
	}
	if verifyOrgApiSecret("enc::opaque", "s256$short$"+strings.Repeat("a", 64), secret) {
		t.Fatal("expected malformed salt length to fail closed")
	}
	if verifyOrgApiSecret("enc::opaque", "s256$"+salt+"$"+strings.Repeat("A", 64), secret) {
		t.Fatal("expected uppercase digest to fail strict hex validation")
	}
	if verifyOrgApiSecret("enc::opaque", "sha256$"+salt+"$"+strings.Repeat("a", 64), secret) {
		t.Fatal("expected unknown hash scheme to fail closed")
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
	salt := "fedcba9876543210fedcba9876543210"
	sealedAPI := "sealed-" + uuid.NewString()
	sealedPlain := "plain-secret-only-in-client"
	sealedHash := makeTestSecretHash(salt, sealedPlain)

	legacyAPI := "legacy-" + uuid.NewString()
	legacyPlain := "legacy-plain-secret"

	expiredAPI := "expired-" + uuid.NewString()
	expiredHash := makeTestSecretHash(salt, sealedPlain)

	damagedAPI := "damaged-" + uuid.NewString()

	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'sealed', $2, 'enc::gAAAAopaque-db-value', $3, $4, 'user', true, $5, $6, now(), now(), false)`,
		uuid.NewString(), sealedAPI, sealedHash, orgID, userID, wsID)
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'legacy', $2, $3, NULL, $4, 'user', true, $5, $6, now(), now(), false)`,
		uuid.NewString(), legacyAPI, legacyPlain, orgID, userID, wsID)
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted, expires_at)
		VALUES ($1, 'expired', $2, 'enc::gAAAAexpired', $3, $4, 'user', true, $5, $6, now(), now(), false, $7)`,
		uuid.NewString(), expiredAPI, expiredHash, orgID, userID, wsID, time.Now().Add(-time.Hour))
	f.exec(`INSERT INTO accounts_orgapikey (id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted)
		VALUES ($1, 'damaged', $2, 'enc::corrupted-no-hash', NULL, $3, 'user', true, $4, $5, now(), now(), false)`,
		uuid.NewString(), damagedAPI, orgID, userID, wsID)

	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		resolver := routingResolver(pool, state)

		res, err := resolver.ValidateKey(ctx, sealedAPI, sealedPlain)
		if err != nil || res == nil || res.OrgID != orgID || res.WorkspaceID != wsID {
			t.Fatalf("state=%v sealed ValidateKey = (%+v, %v)", state, res, err)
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

		res, err = resolver.ValidateKey(ctx, expiredAPI, sealedPlain)
		if err != ErrKeyExpired {
			t.Fatalf("state=%v expired key with valid secret = %v, want ErrKeyExpired", state, err)
		}

		res, err = resolver.ValidateKey(ctx, damagedAPI, "enc::corrupted-no-hash")
		if err != nil || res != nil {
			t.Fatalf("state=%v damaged enc:: without hash must fail closed, got (%+v, %v)", state, res, err)
		}
	}
}
