package server

import (
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func offlineServerTestLookupIP(host string) ([]net.IP, error) {
	h := strings.TrimSuffix(strings.ToLower(strings.TrimSpace(host)), ".")
	if ip := net.ParseIP(h); ip != nil {
		return []net.IP{ip}, nil
	}
	if h == "localhost" || strings.HasSuffix(h, ".localhost") {
		return []net.IP{net.ParseIP("127.0.0.1")}, nil
	}
	if strings.HasSuffix(h, "-aiplatform.googleapis.com") || h == "example.com" || strings.HasSuffix(h, ".example.com") {
		return []net.IP{net.ParseIP("203.0.113.10")}, nil
	}
	switch h {
	case "api.openai.com",
		"generativelanguage.googleapis.com",
		"openrouter.ai",
		"cli-chat-proxy.grok.com",
		"router.huggingface.co",
		"api.anthropic.com",
		"aiplatform.googleapis.com",
		"api.kimi.com",
		"api.groq.com",
		"api.mistral.ai",
		"api.deepseek.com",
		"api.x.ai",
		"api.cohere.com",
		"api.perplexity.ai",
		"api.together.xyz",
		"api.fireworks.ai":
		return []net.IP{net.ParseIP("203.0.113.10")}, nil
	default:
		return nil, &net.DNSError{Err: "no such host", Name: host, IsNotFound: true}
	}
}

type serverLoopbackOnlyTransport struct {
	base http.RoundTripper
}

func (t serverLoopbackOnlyTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	host := req.URL.Hostname()
	ip := net.ParseIP(host)
	if host != "localhost" && (ip == nil || !ip.IsLoopback()) {
		return nil, fmt.Errorf("offline test guard: refusing non-loopback host %q", host)
	}
	return t.base.RoundTrip(req)
}

func TestMain(m *testing.M) {
	stopHoldPrefetch := startHoldExportPrefetch()
	restoreLookup := providers.SetLookupIPForTest(offlineServerTestLookupIP)
	restoreDiscover := providers.SetAutoDiscoverTransport(serverLoopbackOnlyTransport{base: http.DefaultTransport})
	code := m.Run()
	stopHoldPrefetch()
	restoreDiscover()
	restoreLookup()
	os.Exit(code)
}

func TestOfflineAutoDiscoverRefusesNonLoopbackHost(t *testing.T) {
	tr := serverLoopbackOnlyTransport{base: http.DefaultTransport}
	req, err := http.NewRequest(http.MethodGet, "https://api.openai.com/v1/models", nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tr.RoundTrip(req); err == nil {
		t.Fatal("expected non-loopback host to be refused")
	}
}
