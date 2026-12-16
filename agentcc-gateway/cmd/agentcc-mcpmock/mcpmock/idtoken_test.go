package mcpmock

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// decodeIDToken splits an id_token, checks its HS256 signature under
// IDTokenTestKey and returns its header and claims.
func decodeIDToken(t *testing.T, token string) (header, claims map[string]any) {
	t.Helper()
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		t.Fatalf("id_token has %d parts, want 3", len(parts))
	}
	mac := hmac.New(sha256.New, []byte(IDTokenTestKey))
	mac.Write([]byte(parts[0] + "." + parts[1]))
	if sig, err := base64.RawURLEncoding.DecodeString(parts[2]); err != nil || !hmac.Equal(sig, mac.Sum(nil)) {
		t.Errorf("the id_token's signature is not HS256 under IDTokenTestKey")
	}
	for i, out := range []*map[string]any{&header, &claims} {
		raw, err := base64.RawURLEncoding.DecodeString(parts[i])
		if err != nil {
			t.Fatalf("id_token part %d is not base64url: %v", i, err)
		}
		if err := json.Unmarshal(raw, out); err != nil {
			t.Fatalf("id_token part %d is not JSON: %v", i, err)
		}
	}
	return header, claims
}

// TestCodeGrantCarriesAnIDToken: the authorization_code grant's answer
// carries an id_token naming the mock as issuer, the client as audience and
// the signed-in subject with the email <subject>@example.test; a refresh
// answer carries none.
func TestCodeGrantCarriesAnIDToken(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	resource := m.resourceURI()
	client := registerClient(t, srv.URL, "none", "authorization_code", "refresh_token").ClientID
	verifier, challenge := pkcePair()
	q := authQuery(client, resource, challenge, "S256")
	q.Set("login_hint", "subject-a")
	got := authorizeRedirect(t, srv.URL, q)

	before := time.Now().Unix()
	status, tok := tokenCall(t, srv.URL, map[string][]string{"grant_type": {"authorization_code"}, "code": {got.Get("code")},
		"client_id": {client}, "redirect_uri": {testRedirect}, "code_verifier": {verifier}, "resource": {resource}})
	if status != 200 {
		t.Fatalf("token = %d %v", status, tok)
	}
	idToken, _ := tok["id_token"].(string)
	if idToken == "" {
		t.Fatalf("the code grant's answer has no id_token: %v", tok)
	}
	header, claims := decodeIDToken(t, idToken)
	if header["alg"] != "HS256" || header["typ"] != "JWT" {
		t.Errorf("id_token header = %v", header)
	}
	if claims["iss"] != srv.URL || claims["aud"] != client || claims["sub"] != "subject-a" || claims["email"] != "subject-a@example.test" {
		t.Errorf("id_token claims = %v", claims)
	}
	iat, _ := claims["iat"].(float64)
	exp, _ := claims["exp"].(float64)
	if int64(iat) < before-1 || int64(iat) > time.Now().Unix()+1 || exp <= iat {
		t.Errorf("id_token iat %v exp %v", claims["iat"], claims["exp"])
	}

	status, refreshed := tokenCall(t, srv.URL, map[string][]string{"grant_type": {"refresh_token"},
		"refresh_token": {tok["refresh_token"].(string)}, "client_id": {client}})
	if status != 200 {
		t.Fatalf("refresh = %d %v", status, refreshed)
	}
	if _, has := refreshed["id_token"]; has {
		t.Errorf("a refresh answer carries an id_token: %v", refreshed)
	}
}

// TestIDTokenNamesTheDefaultSubject: without a login_hint the subject, and so
// the email, is the mock's default user.
func TestIDTokenNamesTheDefaultSubject(t *testing.T) {
	m, srv := testMock(t, "2026", "oauth")
	client := registerClient(t, srv.URL, "none").ClientID
	verifier, challenge := pkcePair()
	got := authorizeRedirect(t, srv.URL, authQuery(client, m.resourceURI(), challenge, "S256"))
	status, tok := tokenCall(t, srv.URL, map[string][]string{"grant_type": {"authorization_code"}, "code": {got.Get("code")},
		"client_id": {client}, "redirect_uri": {testRedirect}, "code_verifier": {verifier}})
	if status != 200 {
		t.Fatalf("token = %d %v", status, tok)
	}
	idToken, _ := tok["id_token"].(string)
	if _, claims := decodeIDToken(t, idToken); claims["sub"] != defaultSubject || claims["email"] != defaultSubject+"@example.test" {
		t.Errorf("id_token claims = %v", claims)
	}
}
