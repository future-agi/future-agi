package azure

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestSkipTLSReachesAServerWithItsOwnCertificate(t *testing.T) {
	s := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer s.Close()
	for _, skip := range []bool{true, false} {
		p, err := New("azure", config.ProviderConfig{BaseURL: s.URL, APIKey: "k", SkipTLS: skip})
		if err != nil {
			t.Fatal(err)
		}
		resp, err := p.httpClient.Get(s.URL)
		if err == nil {
			_ = resp.Body.Close()
		}
		if (err == nil) != skip {
			t.Errorf("skip_tls %v: %v", skip, err)
		}
		_ = p.Close()
	}
}
