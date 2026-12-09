package gauth

import (
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"
)

const (
	ScopeCloudPlatform = "https://www.googleapis.com/auth/cloud-platform"
	defaultTokenURL    = "https://oauth2.googleapis.com/token"
	metadataTokenPath  = "/computeMetadata/v1/instance/service-accounts/default/token"
	metadataHost       = "metadata.google.internal"
)

// Metadata is a link-local service: do not proxy or follow redirects.
var metadataClient = &http.Client{
	Timeout:       5 * time.Second,
	Transport:     &http.Transport{Proxy: nil},
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

// tokenClient bounds the exchange: Token holds the provider's lock while it
// runs, so a hung exchange would stall every request that needs a token.
var tokenClient = &http.Client{Timeout: 10 * time.Second}

// failedExchangeBackoff is how long a failed exchange stands as the answer, so the requests that
// queued behind it on the lock get its result instead of each repeating it.
const failedExchangeBackoff = time.Second

// VertexEndpoint reports whether base is an official HTTPS Vertex AI endpoint,
// the only kind that may receive ambient operator credentials.
func VertexEndpoint(base string) bool {
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "https" || u.User != nil || (u.Port() != "" && u.Port() != "443") {
		return false
	}
	host := strings.ToLower(u.Hostname())
	return host == "aiplatform.googleapis.com" || strings.HasSuffix(host, "-aiplatform.googleapis.com") || VertexMultiRegionHost(host)
}

// VertexMultiRegionHost reports whether host is a Vertex AI rep endpoint,
// "aiplatform.<location>.rep.googleapis.com" (the eu and us multi-regions use
// this form): exactly one [a-z0-9-] label between the fixed prefix and suffix,
// so a look-alike host such as
// "aiplatform.eu.rep.googleapis.com.example.invalid" does not match.
func VertexMultiRegionHost(host string) bool {
	loc, ok := strings.CutPrefix(host, "aiplatform.")
	if !ok {
		return false
	}
	loc, ok = strings.CutSuffix(loc, ".rep.googleapis.com")
	if !ok || loc == "" {
		return false
	}
	for _, r := range loc {
		if (r < 'a' || r > 'z') && (r < '0' || r > '9') && r != '-' {
			return false
		}
	}
	return true
}

type serviceAccountKey struct {
	ClientEmail string `json:"client_email"`
	PrivateKey  string `json:"private_key"`
	TokenURI    string `json:"token_uri"`
}

type TokenProvider struct {
	mu          sync.Mutex
	clientEmail string
	privateKey  *rsa.PrivateKey
	tokenURL    string
	scope       string
	metadataURL string
	accessToken string
	tokenExpiry time.Time
	failedAt    time.Time // when the last exchange failed
}

func NewTokenProvider(credentialsFile, scope string) (*TokenProvider, error) {
	if credentialsFile == "" {
		credentialsFile = os.Getenv("GOOGLE_APPLICATION_CREDENTIALS")
	}
	if credentialsFile == "" {
		host := os.Getenv("GCE_METADATA_HOST")
		if host == "" {
			host = metadataHost
		}
		u, err := url.Parse("http://" + host)
		if err != nil || u.Hostname() == "" || u.Host != host || u.User != nil {
			return nil, fmt.Errorf("gauth: GCE_METADATA_HOST must be a host or host:port")
		}
		u.Path = metadataTokenPath
		if scope != "" {
			u.RawQuery = url.Values{"scopes": {scope}}.Encode()
		}
		return &TokenProvider{metadataURL: u.String()}, nil
	}

	data, err := os.ReadFile(credentialsFile)
	if err != nil {
		return nil, fmt.Errorf("gauth: read credentials file: %w", err)
	}
	return NewTokenProviderJSON(data, scope)
}

// NewTokenProviderJSON loads a service account without writing its private key to disk.
// Managed providers receive this value from encrypted per-organization credentials.
func NewTokenProviderJSON(data []byte, scope string) (*TokenProvider, error) {
	var sa serviceAccountKey
	if err := json.Unmarshal(data, &sa); err != nil {
		return nil, fmt.Errorf("gauth: parse service account JSON: %w", err)
	}
	if sa.ClientEmail == "" || sa.PrivateKey == "" {
		return nil, fmt.Errorf("gauth: service account JSON requires client_email and private_key")
	}
	if sa.TokenURI != "" && sa.TokenURI != defaultTokenURL {
		return nil, fmt.Errorf("gauth: unsupported Google token URI")
	}

	block, _ := pem.Decode([]byte(sa.PrivateKey))
	if block == nil {
		return nil, fmt.Errorf("gauth: failed to decode PEM private key")
	}
	key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, fmt.Errorf("gauth: parse private key: %w", err)
	}
	rsaKey, ok := key.(*rsa.PrivateKey)
	if !ok {
		return nil, fmt.Errorf("gauth: private key is not RSA")
	}

	tokenURL := defaultTokenURL
	if sa.TokenURI != "" {
		tokenURL = sa.TokenURI
	}

	return &TokenProvider{
		clientEmail: sa.ClientEmail,
		privateKey:  rsaKey,
		tokenURL:    tokenURL,
		scope:       scope,
	}, nil
}

func (t *TokenProvider) Token() (token string) {
	t.mu.Lock()
	defer t.mu.Unlock()

	if t.accessToken != "" && time.Now().Before(t.tokenExpiry) {
		return t.accessToken
	}
	if time.Since(t.failedAt) < failedExchangeBackoff {
		return ""
	}
	defer func() {
		if token == "" {
			t.failedAt = time.Now()
		}
	}()

	now := time.Now()
	if t.metadataURL != "" {
		return t.metadataToken(now)
	}
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"RS256","typ":"JWT"}`))
	claims := fmt.Sprintf(
		`{"iss":%q,"scope":%q,"aud":%q,"exp":%d,"iat":%d}`,
		t.clientEmail, t.scope, t.tokenURL,
		now.Add(time.Hour).Unix(), now.Unix(),
	)
	claimsEnc := base64.RawURLEncoding.EncodeToString([]byte(claims))
	sigInput := header + "." + claimsEnc

	hash := sha256.Sum256([]byte(sigInput))
	sig, err := rsa.SignPKCS1v15(rand.Reader, t.privateKey, crypto.SHA256, hash[:])
	if err != nil {
		slog.Warn("gauth: JWT sign error", "error", err)
		return ""
	}
	jwt := sigInput + "." + base64.RawURLEncoding.EncodeToString(sig)

	form := "grant_type=" + url.QueryEscape("urn:ietf:params:oauth:grant-type:jwt-bearer") + "&assertion=" + jwt
	resp, err := tokenClient.Post(t.tokenURL, "application/x-www-form-urlencoded", strings.NewReader(form)) //nolint:noctx
	if err != nil {
		slog.Warn("gauth: token exchange error", "error", err)
		return ""
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		slog.Warn("gauth: token exchange rejected", "status", resp.StatusCode)
		return ""
	}

	return t.cacheResponse(resp, now)
}

// metadataToken exchanges the workload identity attached to this pod for an
// access token. Token holds the same lock and applies the same failure backoff
// as the service-account JWT path.
func (t *TokenProvider) metadataToken(now time.Time) string {
	req, err := http.NewRequest(http.MethodGet, t.metadataURL, nil) //nolint:noctx
	if err != nil {
		slog.Warn("gauth: invalid metadata token request")
		return ""
	}
	req.Header.Set("Metadata-Flavor", "Google")
	resp, err := metadataClient.Do(req)
	if err != nil {
		slog.Warn("gauth: metadata server unavailable")
		return ""
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		slog.Warn("gauth: metadata token request rejected", "status", resp.StatusCode)
		return ""
	}
	return t.cacheResponse(resp, now)
}

func (t *TokenProvider) cacheResponse(resp *http.Response, now time.Time) string {
	var tokenResp struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int    `json:"expires_in"`
	}
	var body io.Reader = resp.Body
	if t.metadataURL != "" {
		body = io.LimitReader(body, 64<<10)
	}
	if err := json.NewDecoder(body).Decode(&tokenResp); err != nil {
		if t.metadataURL != "" {
			slog.Warn("gauth: invalid metadata token response")
		} else {
			slog.Warn("gauth: token decode error", "error", err)
		}
		return ""
	}
	if t.metadataURL != "" && (tokenResp.ExpiresIn <= 0 || tokenResp.AccessToken == "") {
		slog.Warn("gauth: invalid metadata token response")
		return ""
	}
	t.accessToken = tokenResp.AccessToken
	t.tokenExpiry = now.Add(time.Duration(tokenResp.ExpiresIn-60) * time.Second)
	return t.accessToken
}

// Invalidate discards the cached access token after Google rejected it. Google can revoke a token
// before its advertised expiry; the next request should exchange a fresh service-account
// assertion instead of replaying the rejected token until the clock wins. rejected is the token
// the failed request carried: requests in flight with an older token get their own rejections,
// which must not discard the token fetched after the first one.
func (t *TokenProvider) Invalidate(rejected string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if rejected != t.accessToken {
		return
	}
	t.accessToken = ""
	t.tokenExpiry = time.Time{}
}
