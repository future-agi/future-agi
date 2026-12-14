package config

import (
	"slices"
	"testing"
)

// Every credential a configured provider carries is listed, so the gateway
// can remove it from the error text it records; ordinary header values are
// not.
func TestProviderCredentials(t *testing.T) {
	headers := map[string]string{}
	headers["Authorization"] = "Bearer header-token-value-0002"
	headers["x-api-key"] = " header-key-value-0003 "
	headers["anthropic-version"] = "2023-06-01"
	headers["Content-Type"] = "application/json"

	cfg := &Config{Providers: map[string]ProviderConfig{}}
	cfg.Providers["azure"] = ProviderConfig{APIKey: "azure-config-value-0001", Headers: headers}
	cfg.Providers["bedrock"] = ProviderConfig{AWSSecretAccessKey: "aws-secret-value-0004", AWSSessionToken: "aws-session-value-0005"}
	cfg.Providers["local"] = ProviderConfig{}

	got := cfg.ProviderCredentials()
	for _, want := range []string{
		"azure-config-value-0001",
		"Bearer header-token-value-0002",
		"header-token-value-0002",
		"header-key-value-0003",
		"aws-secret-value-0004",
		"aws-session-value-0005",
	} {
		if !slices.Contains(got, want) {
			t.Errorf("a configured credential is missing (%d listed)", len(got))
		}
	}
	for _, notSecret := range []string{"2023-06-01", "application/json", ""} {
		if slices.Contains(got, notSecret) {
			t.Errorf("an ordinary header value %q was listed as a credential", notSecret)
		}
	}

	if (*Config)(nil).ProviderCredentials() != nil {
		t.Error("a nil config listed credentials")
	}
}

// Headers known to carry an identifier, type, version, scope or limit are not
// listed, while every header that carries a credential is.
func TestProviderCredentials_HeaderNames(t *testing.T) {
	excluded := map[string]string{
		"x-api-key-id":       "excluded-id-value-0101",
		"x-auth-type":        "excluded-type-value-0102",
		"x-auth-scheme":      "excluded-scheme-value-0103",
		"x-token-version":    "excluded-version-value-0104",
		"x-token-scope":      "excluded-scope-value-0105",
		"x-token-scopes":     "excluded-scopes-value-0106",
		"x-key-limit":        "excluded-limit-value-0107",
		"x-key-budget":       "excluded-budget-value-0108",
		"Idempotency-Key":    "excluded-idem-value-0109",
		"x-portkey-provider": "excluded-provider-value-0110",
	}
	included := map[string]string{
		"Authorization":        "included-auth-value-0201",
		"api-key":              "included-api-value-0202",
		"x-api-key":            "included-xapi-value-0203",
		"x-goog-api-key":       "included-goog-value-0204",
		"x-amz-security-token": "included-amz-value-0205",
		"X-Portkey-Api-Key":    "included-portkey-value-0206",
	}
	headers := map[string]string{}
	for name, value := range excluded {
		headers[name] = value
	}
	for name, value := range included {
		headers[name] = value
	}

	cfg := &Config{Providers: map[string]ProviderConfig{"p": {Headers: headers}}}
	got := cfg.ProviderCredentials()
	for name, value := range excluded {
		if slices.Contains(got, value) {
			t.Errorf("the value of header %q was listed as a credential", name)
		}
		if credentialHeaderName(name) {
			t.Errorf("header %q was treated as a credential name", name)
		}
	}
	for name, value := range included {
		if !slices.Contains(got, value) {
			t.Errorf("the value of header %q is missing", name)
		}
	}
}

// The second word of a header value is listed on its own only after a known
// scheme; the whole value is listed either way.
func TestProviderCredentials_SchemeToken(t *testing.T) {
	cfg := &Config{Providers: map[string]ProviderConfig{"p": {Headers: map[string]string{
		"Authorization": "bearer scheme-token-value-0301",
		"x-api-key":     "unknown-scheme second-word-value-0302",
		"x-fal-auth":    "Key key-scheme-token-value-0303",
	}}}}
	got := cfg.ProviderCredentials()
	for _, want := range []string{
		"bearer scheme-token-value-0301",
		"scheme-token-value-0301",
		"unknown-scheme second-word-value-0302",
		"Key key-scheme-token-value-0303",
		"key-scheme-token-value-0303",
	} {
		if !slices.Contains(got, want) {
			t.Errorf("a configured credential is missing (%d listed)", len(got))
		}
	}
	if slices.Contains(got, "second-word-value-0302") {
		t.Error("the second word after an unknown scheme was listed")
	}
}

// A Google service account's private key is listed; the rest of its key
// file, and a value that is not a key file, add nothing.
func TestProviderCredentials_ServiceAccountPrivateKey(t *testing.T) {
	privateKey := "-----BEGIN PRIVATE KEY-----\nservice-account-value-0006\n-----END PRIVATE KEY-----\n"
	accountJSON := `{"type":"service_account","client_email":"gateway@example.invalid","private_key":"-----BEGIN PRIVATE KEY-----\nservice-account-value-0006\n-----END PRIVATE KEY-----\n"}`

	cfg := &Config{Providers: map[string]ProviderConfig{}}
	cfg.Providers["vertex"] = ProviderConfig{ServiceAccountJSON: accountJSON}
	cfg.Providers["broken"] = ProviderConfig{ServiceAccountJSON: "not json"}

	got := cfg.ProviderCredentials()
	if !slices.Contains(got, privateKey) {
		t.Errorf("the service account's private key is missing (%d listed)", len(got))
	}
	if len(got) != 1 {
		t.Errorf("listed %d values, want the private key alone", len(got))
	}
	if ServiceAccountPrivateKey("") != "" || ServiceAccountPrivateKey("not json") != "" {
		t.Error("a value that is not a key file yielded a private key")
	}
}

// The video service's provider keys and its S3 secret key are listed;
// identifiers that are not secret are not.
func TestVideoCredentials(t *testing.T) {
	cfg := &Config{}
	cfg.Video.Providers = map[string]VideoProviderConfig{
		"byteplus":   {APIKey: "video-provider-value-0007", Region: "ap-southeast-1"},
		"openrouter": {CredentialRef: "provider:openrouter"},
	}
	cfg.Video.Artifacts.S3 = VideoS3Config{Bucket: "videos", AccessKey: "access-id-value", SecretKey: "video-s3-value-0008"}

	got := cfg.VideoCredentials()
	for _, want := range []string{"video-provider-value-0007", "video-s3-value-0008"} {
		if !slices.Contains(got, want) {
			t.Errorf("a video credential is missing (%d listed)", len(got))
		}
	}
	for _, notSecret := range []string{"videos", "ap-southeast-1", "provider:openrouter", ""} {
		if slices.Contains(got, notSecret) {
			t.Errorf("%q was listed as a credential", notSecret)
		}
	}
	if (*Config)(nil).VideoCredentials() != nil {
		t.Error("a nil config listed credentials")
	}
}

// The tokens and API keys sent to A2A agents and upstream MCP servers are
// listed, whether or not the feature is enabled; header names, URLs and auth
// types are not.
func TestAgentCredentials(t *testing.T) {
	cfg := &Config{}
	cfg.A2A.Agents = map[string]A2AAgentConfig{
		"bearer":  {URL: "https://agent.example.test", Auth: A2AAgentAuth{Type: "bearer", Token: "a2a-token-value-0009"}},
		"api-key": {URL: "https://other.example.test", Auth: A2AAgentAuth{Type: "api_key", Header: "X-Agent-Key", Key: "a2a-key-value-0010"}},
		"open":    {URL: "https://open.example.test"},
	}
	cfg.MCP.Servers = map[string]MCPServerConfig{
		"bearer":  {URL: "https://mcp.example.test", Auth: MCPAuthConfig{Type: "bearer", Token: "mcp-token-value-0011"}},
		"api-key": {URL: "https://tools.example.test", Auth: MCPAuthConfig{Type: "api_key", Header: "X-Tool-Key", Key: "mcp-key-value-0012"}},
		"stdio":   {Command: "tool-server", Transport: "stdio"},
	}

	got := cfg.AgentCredentials()
	for _, want := range []string{"a2a-token-value-0009", "a2a-key-value-0010", "mcp-token-value-0011", "mcp-key-value-0012"} {
		if !slices.Contains(got, want) {
			t.Errorf("an agent or MCP credential is missing (%d listed)", len(got))
		}
	}
	if len(got) != 4 {
		t.Errorf("listed %d values, want the 4 credentials alone", len(got))
	}
	if (*Config)(nil).AgentCredentials() != nil {
		t.Error("a nil config listed credentials")
	}
}
