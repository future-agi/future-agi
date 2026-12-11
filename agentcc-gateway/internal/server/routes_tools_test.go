package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/toolrouter"
)

func TestGatewayToolsRoutesListSearchExecute(t *testing.T) {
	s := &Server{}

	// 1. GET /v1/tools (REST-served connector aws-lambda has tools; vendor_mcp-only github has 0 REST tools)
	listReq := httptest.NewRequest(http.MethodGet, "/v1/tools?connector=aws-lambda&limit=10&connectors_limit=25", nil)
	listRec := httptest.NewRecorder()
	s.handleListTools(listRec, listReq)
	if listRec.Code != http.StatusOK {
		t.Fatalf("GET /v1/tools status = %d, want 200", listRec.Code)
	}
	var listBody struct {
		ConnectorCount  int              `json:"connector_count"`
		TotalConnectors int              `json:"totalConnectors"`
		ToolCount       int              `json:"tool_count"`
		TotalTools      int              `json:"totalTools"`
		TotalMatched    int              `json:"total_matched"`
		VerticalCounts  map[string]int   `json:"verticalCounts"`
		Connectors      []map[string]any `json:"connectors"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &listBody); err != nil {
		t.Fatalf("decode /v1/tools: %v", err)
	}
	if listBody.ConnectorCount < 2048 || listBody.TotalConnectors != listBody.ConnectorCount {
		t.Fatalf("GET /v1/tools connector_count = %d (totalConnectors %d), want >= 2048", listBody.ConnectorCount, listBody.TotalConnectors)
	}
	if listBody.ToolCount < 20000 || listBody.TotalTools != listBody.ToolCount {
		t.Fatalf("GET /v1/tools tool_count = %d (totalTools %d), want >= 20000", listBody.ToolCount, listBody.TotalTools)
	}
	if len(listBody.VerticalCounts) < 25 {
		t.Fatalf("GET /v1/tools verticalCounts len = %d, want >= 25", len(listBody.VerticalCounts))
	}
	if len(listBody.Connectors) != 25 {
		t.Fatalf("GET /v1/tools paginated connectors len = %d, want 25", len(listBody.Connectors))
	}
	if listBody.TotalMatched < 1 {
		t.Fatalf("GET /v1/tools?connector=aws-lambda total_matched = %d, want >= 1", listBody.TotalMatched)
	}

	// 2. POST /v1/tools/search (+ p95 < 25ms latency proof over 100 queries)
	searchQueries := []string{
		"invoke aws lambda function",
		"list s3 buckets storage",
		"create calendar event meeting",
		"send email notification",
		"query database records",
	}
	var latMs []float64
	for i := 0; i < 100; i++ {
		q := searchQueries[i%len(searchQueries)]
		searchReq := httptest.NewRequest(http.MethodPost, "/v1/tools/search", strings.NewReader(`{"query":"`+q+`","top_k":5}`))
		searchRec := httptest.NewRecorder()
		t0 := time.Now()
		s.handleSearchTools(searchRec, searchReq)
		latMs = append(latMs, float64(time.Since(t0).Microseconds())/1000.0)
		if searchRec.Code != http.StatusOK {
			t.Fatalf("POST /v1/tools/search status = %d, want 200", searchRec.Code)
		}
		if i == 0 {
			var searchBody toolrouter.SearchResponse
			if err := json.Unmarshal(searchRec.Body.Bytes(), &searchBody); err != nil {
				t.Fatalf("decode /v1/tools/search: %v", err)
			}
			if searchBody.TotalToolsIndexed < 20000 || len(searchBody.Results) == 0 {
				t.Fatalf("unexpected search response: %+v", searchBody)
			}
			if searchBody.TokenReductionPct < 99.9 {
				t.Errorf("TokenReductionPct = %.4f%%, want >= 99.9%%", searchBody.TokenReductionPct)
			}
			if searchBody.Results[0].Connector != "aws-lambda" {
				t.Errorf("expected top hit connector aws-lambda, got %s (%s)", searchBody.Results[0].Connector, searchBody.Results[0].FullName)
			}
		}
	}
	sort.Float64s(latMs)
	p95 := latMs[int(float64(len(latMs))*0.95)]
	t.Logf("HTTP /v1/tools/search 100-query latency: p50=%.3fms p95=%.3fms", latMs[len(latMs)/2], p95)
	if p95 >= 25.0 {
		t.Fatalf("HTTP /v1/tools/search p95 = %.3fms, want < 25.0ms", p95)
	}

	// 3. POST /v1/tools/execute (unserved vendor_mcp-only app returns 404 tool_not_found; REST-served tool compiles dry-run URL)
	unservedReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"github__get_repository","arguments":{"owner":"future-agi","repo":"omega"}}`))
	unservedRec := httptest.NewRecorder()
	s.handleExecuteTool(unservedRec, unservedReq)
	if unservedRec.Code != http.StatusNotFound {
		t.Fatalf("unserved REST app status = %d, want 404 (%s)", unservedRec.Code, unservedRec.Body.String())
	}

	execReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"aws-lambda__invoke_function","arguments":{"FunctionName":"score-eval"}}`))
	execRec := httptest.NewRecorder()
	s.handleExecuteTool(execRec, execReq)
	if execRec.Code != http.StatusOK {
		t.Fatalf("POST /v1/tools/execute status = %d, want 200 (%s)", execRec.Code, execRec.Body.String())
	}
	var execBody toolrouter.ExecuteResponse
	if err := json.Unmarshal(execRec.Body.Bytes(), &execBody); err != nil {
		t.Fatalf("decode /v1/tools/execute: %v", err)
	}
	if !execBody.OK || execBody.Request == nil || !strings.Contains(execBody.Request.URL, "score-eval") {
		t.Fatalf("unexpected execute response: %+v", execBody)
	}

	// 4. Truth F7: dry_run=false MUST return 501 execution_not_supported (never lie with ok:true).
	liveReq := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"aws-lambda__invoke_function","arguments":{"FunctionName":"score-eval"},"dry_run":false}`))
	liveRec := httptest.NewRecorder()
	s.handleExecuteTool(liveRec, liveReq)
	if liveRec.Code != http.StatusNotImplemented {
		t.Fatalf("POST /v1/tools/execute dry_run=false status = %d, want 501; body=%s", liveRec.Code, liveRec.Body.String())
	}
	var liveBody toolrouter.ExecuteResponse
	if err := json.Unmarshal(liveRec.Body.Bytes(), &liveBody); err != nil {
		t.Fatalf("decode dry_run=false response: %v", err)
	}
	if liveBody.OK || liveBody.Code != "execution_not_supported" {
		t.Fatalf("dry_run=false got %+v, want OK=false Code=execution_not_supported", liveBody)
	}
}
