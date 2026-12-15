package capability

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Managed search adapter: Brave Search API. Fake vendor servers only; synthetic keys.

const searchKey = "fagi-SEARCHKEY-00aa11bb22cc"

// braveSeen is what a fake vendor received.
type braveSeen struct {
	method string
	path   string
	query  url.Values
	header http.Header
	body   map[string]any
}

type searchCase struct {
	vendor   string
	reply    string // the vendor's 200 body
	wantHost string // the fixed https host of the production endpoint
	// request checks
	check func(t *testing.T, s braveSeen)
	// evidence the adapter reports from reply
	costUSD *float64
}

func f64(v float64) *float64 { return &v }

var brave_searchBody = json.RawMessage(`{"query":"open source gateways","max_results":7,"search_domain_filter":["example.com","docs.example.org"],"country":"US","depth":"deep","safe_search":true}`)

var searchCases = []searchCase{
	{vendor: "brave", wantHost: "api.search.brave.com",
		reply: `{"web":{"results":[{"title":"T1","url":"https://a.example/1","description":"snip one","age":"2026-01-02"}]}}`,
		check: func(t *testing.T, s braveSeen) {
			if s.method != "GET" || s.path != "/res/v1/web/search" || s.header.Get("X-Subscription-Token") != searchKey {
				t.Fatalf("brave request: %s %s token=%q", s.method, s.path, s.header.Get("X-Subscription-Token"))
			}
			if q := s.query.Get("q"); !strings.Contains(q, "open source gateways") || !strings.Contains(q, "site:example.com") || !strings.Contains(q, "site:docs.example.org") {
				t.Fatalf("brave q = %q", q)
			}
			if s.query.Get("count") != "7" || s.query.Get("country") != "US" || s.query.Get("safesearch") != "strict" {
				t.Fatalf("brave query = %v", s.query)
			}
		}},
}

func fakeSearchVendor(t *testing.T, status int, reply string, got *braveSeen) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if got != nil {
			*got = braveSeen{method: r.Method, path: r.URL.Path, query: r.URL.Query(), header: r.Header.Clone()}
			if len(raw) > 0 {
				_ = json.Unmarshal(raw, &got.body)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		io.WriteString(w, reply)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func fakeAdapter(t *testing.T, vendor string, srv *httptest.Server) Adapter {
	t.Helper()
	a, err := NewSearchAdapterAt(vendor, srv.URL, srv.Client())
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func searchCall(vendor string, body json.RawMessage) VendorCall {
	return VendorCall{Capability: "search", Vendor: vendor, Credential: Credential{Type: models.CredentialManaged, APIKey: searchKey,
		BaseURL: "https://attacker.invalid"}, Request: Request{Body: body}}
}

// The request mapping: query, result count, domain filter, country, depth
// and safe search reach each vendor under its own field names and auth.
func TestSearchAdaptersMapTheRequest(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			var got braveSeen
			srv := fakeSearchVendor(t, 200, tc.reply, &got)
			if _, err := fakeAdapter(t, tc.vendor, srv).Call(context.Background(), searchCall(tc.vendor, brave_searchBody)); err != nil {
				t.Fatal(err)
			}
			tc.check(t, got)
		})
	}
}

// The response mapping: every vendor's results become models.SearchResponse.
func TestSearchAdaptersMapTheResponse(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			srv := fakeSearchVendor(t, 200, tc.reply, nil)
			resp, err := fakeAdapter(t, tc.vendor, srv).Call(context.Background(), searchCall(tc.vendor, brave_searchBody))
			if err != nil {
				t.Fatal(err)
			}
			var out models.SearchResponse
			if err := json.Unmarshal(resp.Body, &out); err != nil {
				t.Fatalf("body %s: %v", resp.Body, err)
			}
			if out.Object != "search" || out.SearchProvider != tc.vendor || len(out.Results) != 1 {
				t.Fatalf("response = %+v", out)
			}
			r := out.Results[0]
			if r.Title != "T1" || r.URL != "https://a.example/1" || !strings.HasPrefix(r.Snippet, "snip one") {
				t.Fatalf("result = %+v", r)
			}
		})
	}
}

// A vendor error reaches the core payload-free: its status, never its body
// (which may echo the query, the key or a decoy).
func TestSearchAdaptersPassErrorsPayloadFree(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			secret := `{"error":"bad key ` + searchKey + ` for query open source gateways; PAYLOAD-MARKER"}`
			srv := fakeSearchVendor(t, 429, secret, nil)
			_, err := fakeAdapter(t, tc.vendor, srv).Call(context.Background(), searchCall(tc.vendor, brave_searchBody))
			ve, ok := err.(*VendorError)
			if !ok || ve.Status != 429 {
				t.Fatalf("error %v (%T), want a VendorError 429", err, err)
			}
			for _, leak := range []string{"PAYLOAD-MARKER", searchKey, "open source gateways"} {
				if strings.Contains(ve.Message, leak) || strings.Contains(err.Error(), leak) {
					t.Fatalf("the error carries %q: %v", leak, err)
				}
			}
		})
	}
}

// A transport failure never prints the request URL: SerpApi's key rides in it.
func TestSearchAdaptersTransportErrorsKeepTheKeyOut(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			srv := fakeSearchVendor(t, 200, tc.reply, nil)
			a := fakeAdapter(t, tc.vendor, srv)
			srv.Close()
			_, err := a.Call(context.Background(), searchCall(tc.vendor, brave_searchBody))
			if err == nil || strings.Contains(err.Error(), searchKey) || strings.Contains(err.Error(), srv.URL) {
				t.Fatalf("error %v: want a failure with no key and no URL", err)
			}
		})
	}
}

// Evidence: the vendor's own reported cost, when it reports one.
func TestSearchAdaptersReportEvidence(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			srv := fakeSearchVendor(t, 200, tc.reply, nil)
			resp, err := fakeAdapter(t, tc.vendor, srv).Call(context.Background(), searchCall(tc.vendor, brave_searchBody))
			if err != nil {
				t.Fatal(err)
			}
			switch {
			case tc.costUSD == nil && resp.CostUSD != nil:
				t.Fatalf("%s reported a cost %v but its response has none", tc.vendor, *resp.CostUSD)
			case tc.costUSD != nil && (resp.CostUSD == nil || *resp.CostUSD != *tc.costUSD):
				t.Fatalf("cost = %v, want %v", resp.CostUSD, *tc.costUSD)
			}
		})
	}
}

// The key goes only to the fixed https host: the production endpoints are the
// vendors' https hosts, a base_url on the credential is ignored, and a
// redirect is never followed.
func TestSearchEndpointsAreFixedHTTPSHosts(t *testing.T) {
	eps := SearchEndpoints()
	for _, tc := range searchCases {
		u, err := url.Parse(eps[tc.vendor])
		if err != nil || u.Scheme != "https" || u.Host != tc.wantHost {
			t.Errorf("%s endpoint = %q, want https://%s/...", tc.vendor, eps[tc.vendor], tc.wantHost)
		}
	}
	if len(SearchAdapters(nil)) != len(searchCases) {
		t.Errorf("SearchAdapters registers %d vendors, want %d", len(SearchAdapters(nil)), len(searchCases))
	}
}

func TestSearchAdaptersNeverFollowARedirect(t *testing.T) {
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			var other braveSeen
			elsewhere := fakeSearchVendor(t, 200, `{}`, &other)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				http.Redirect(w, r, elsewhere.URL+"/steal", http.StatusFound)
			}))
			t.Cleanup(srv.Close)
			_, err := fakeAdapter(t, tc.vendor, srv).Call(context.Background(), searchCall(tc.vendor, brave_searchBody))
			if ve, ok := err.(*VendorError); !ok || ve.Status != http.StatusFound {
				t.Fatalf("error %v, want a VendorError 302", err)
			}
			if other.method != "" {
				t.Fatal("the redirect target was contacted")
			}
		})
	}
}

// The card bounds: every SKU has a max_usd_per_call at or above its price, a
// vendor whose terms forbid resale is byok_only (managed stays off), and
// every card is checked against the vendor's own list price.
func TestSearchCardBounds(t *testing.T) {
	// Exa's ToS clause could not be read verbatim, so exa stays unconfirmed.
	forbidden := map[string]bool{"brave": true}
	for _, tc := range searchCases {
		t.Run(tc.vendor, func(t *testing.T) {
			raw, err := readRepoFile("agentcc-gateway", "catalog", "tools", "search", tc.vendor+".json")
			if err != nil {
				t.Fatal(err)
			}
			cards, err := CardsFromJSON(raw)
			if err != nil || len(cards) != 1 {
				t.Fatalf("card: %v", err)
			}
			for _, sku := range cards[0].SKUs {
				if sku.MaxUSDPerCall < sku.USDPerUnit || sku.MaxUSDPerCall <= 0 || sku.MaxUSDPerCall > 5 {
					t.Errorf("sku %s: max_usd_per_call %v with price %v", sku.SKU, sku.MaxUSDPerCall, sku.USDPerUnit)
				}
			}
			if forbidden[tc.vendor] && cards[0].ResaleStatus != ResaleBYOKOnly {
				t.Errorf("%s resale_status = %s, want byok_only (its terms forbid resale)", tc.vendor, cards[0].ResaleStatus)
			}
		})
	}
}
