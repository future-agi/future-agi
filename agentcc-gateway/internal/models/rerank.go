package models

import "encoding/json"

// RerankRequest represents a reranking request (Cohere-compatible format).
type RerankRequest struct {
	Model           string   `json:"model"`
	Query           string   `json:"query"`
	Documents       []string `json:"documents"`
	TopN            *int     `json:"top_n,omitempty"`
	ReturnDocuments bool     `json:"return_documents,omitempty"`
}

// RerankResponse represents a reranking response.
type RerankResponse struct {
	ID      string                     `json:"id"`
	Results []RerankResult             `json:"results"`
	Meta    *RerankMeta                `json:"meta,omitempty"`
	Usage   *Usage                     `json:"usage,omitempty"`
	Extra   map[string]json.RawMessage `json:"-"`
}

// UnmarshalJSON preserves unknown top-level response fields (such as reported cost).
func (r *RerankResponse) UnmarshalJSON(data []byte) error {
	type alias RerankResponse
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	var a alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*r = RerankResponse(a)
	delete(raw, "id")
	delete(raw, "results")
	delete(raw, "meta")
	delete(raw, "usage")
	if len(raw) > 0 {
		r.Extra = raw
	}
	return nil
}

// MarshalJSON re-emits known fields alongside preserved top-level extras.
func (r RerankResponse) MarshalJSON() ([]byte, error) {
	if len(r.Extra) == 0 {
		type alias RerankResponse
		return json.Marshal(alias(r))
	}
	out := make(map[string]any, len(r.Extra)+4)
	for k, v := range r.Extra {
		out[k] = v
	}
	out["id"] = r.ID
	out["results"] = r.Results
	if r.Meta != nil {
		out["meta"] = r.Meta
	}
	if r.Usage != nil {
		out["usage"] = r.Usage
	}
	return json.Marshal(out)
}

// ReportedCostExtra returns vendor-reported cost fields when present.
func (r *RerankResponse) ReportedCostExtra() map[string]json.RawMessage {
	if r == nil {
		return nil
	}
	if r.Usage != nil && len(r.Usage.Extra) > 0 {
		return r.Usage.Extra
	}
	if len(r.Extra) > 0 {
		return r.Extra
	}
	return nil
}

// HasReportedCost reports whether r carries an explicit, valid bounded
// vendor-reported cost (ignoring arbitrary metadata extras).
func (r *RerankResponse) HasReportedCost() bool {
	if r == nil {
		return false
	}
	if r.Usage != nil && r.Usage.HasReportedCost() && *r.Usage.Cost <= 1000.0 {
		return true
	}
	return HasValidReportedCostExtra(r.ReportedCostExtra(), 1000.0)
}

// InputTokens returns upstream-reported token count for token-priced rerankers,
// or 0 when none was reported.
func (r *RerankResponse) InputTokens() int {
	if r == nil {
		return 0
	}
	if r.Usage != nil {
		if r.Usage.PromptTokens > 0 {
			return r.Usage.PromptTokens
		}
		if r.Usage.TotalTokens > 0 {
			return r.Usage.TotalTokens
		}
	}
	if r.Meta != nil && r.Meta.BilledUnits != nil {
		if n := r.Meta.BilledUnits["input_tokens"]; n > 0 {
			return n
		}
		if n := r.Meta.BilledUnits["tokens"]; n > 0 {
			return n
		}
	}
	return 0
}

// RerankResult is a single reranked document.
type RerankResult struct {
	Index          int             `json:"index"`
	RelevanceScore float64         `json:"relevance_score"`
	Document       *RerankDocument `json:"document,omitempty"`
}

// RerankDocument is a document in a rerank result.
type RerankDocument struct {
	Text string `json:"text"`
}

// RerankMeta contains billing metadata for rerank requests.
type RerankMeta struct {
	BilledUnits map[string]int `json:"billed_units,omitempty"`
}

// RerankSearchUnitsMetadataKey is the request metadata key under which the
// rerank handler records the search units the upstream billed (plan V8a).
const RerankSearchUnitsMetadataKey = "search_units"

// SearchUnits is the search units the upstream billed for r, 0 when it
// reported none.
func (r *RerankResponse) SearchUnits() int {
	if r == nil || r.Meta == nil {
		return 0
	}
	return r.Meta.BilledUnits["search_units"]
}
