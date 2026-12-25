package server

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/modeldb/orgdb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// leaveOutWhatTheModelLacks keeps a request that was translated from another API
// answerable. The translation carries the schema that the answer should follow.
// A model that is not known to take one, or not such a one, would refuse the
// whole request for it. Then the request goes without the schema, and the answer
// names it. An organization can say that its model takes one, in its Model
// Database. A chat client's own request is never changed here.
func (h *Handlers) leaveOutWhatTheModelLacks(rc *models.RequestContext, req *models.ChatCompletionRequest, orgCfg *tenant.OrgConfig) {
	if req == nil || req.TranslatedFrom == "" {
		return
	}
	schema := models.AnswerSchema(req.ResponseFormat)
	if schema == nil {
		return
	}
	info := h.modelOf(rc, req, orgCfg)
	if info != nil && info.Capabilities.ResponseSchema && schemaRootFits(schema, req.Model) && h.apiTakesSchema(rc, req) {
		return
	}
	req.ResponseFormat = nil
	if req.TranslatedFrom == "google" {
		// The client asked for JSON besides, which a model without schemas can do.
		req.ResponseFormat = &models.ResponseFormat{Type: "json_object"}
	}
	rc.TranslationDrops = append(slices.Clone(rc.TranslationDrops), "response_schema_unsupported")
	rc.SetRouteDrops(nil) // into the metadata, from where a cached answer reads them
}

// apiTakesSchema is false when the translation for the request's provider would
// leave this schema out: then it goes here, before the tokens of the request are
// counted. It is false too for an API that has JSON mode only, whatever its
// models can do elsewhere:
// https://api-docs.deepseek.com/api/create-chat-completion
// https://docs.z.ai/api-reference/llm/chat-completion
func (h *Handlers) apiTakesSchema(rc *models.RequestContext, req *models.ChatCompletionRequest) bool {
	provider, _ := h.servingProvider(rc)
	if route, ok := provider.(interface {
		ChatRouteDrops(*models.ChatCompletionRequest) (models.ChatRoute, []string)
	}); ok {
		if _, drops := route.ChatRouteDrops(req); slices.Contains(drops, "json_schema") {
			return false
		}
	}
	if typed, ok := provider.(interface{ ConfiguredType() string }); ok {
		switch strings.ToLower(typed.ConfiguredType()) {
		case "deepseek", "zai":
			return false
		}
	}
	hoster, ok := provider.(interface{ BaseURLHost() string })
	if !ok {
		return true
	}
	host := "." + strings.ToLower(hoster.BaseURLHost())
	return !strings.HasSuffix(host, ".deepseek.com") && !strings.HasSuffix(host, ".z.ai") && !strings.HasSuffix(host, ".bigmodel.cn")
}

// modelOf is what the model database says of the request's model, with the
// organization's own entries on top, or nil.
func (h *Handlers) modelOf(rc *models.RequestContext, req *models.ChatCompletionRequest, orgCfg *tenant.OrgConfig) *modeldb.ModelInfo {
	var info *modeldb.ModelInfo
	id := req.Model
	if h.modelDB != nil {
		if db := h.modelDB.Load(); db != nil {
			// A model that is sold through the gateway stands under its provider.
			for _, name := range []string{rc.Provider + "/" + rc.Model, rc.Provider + "/" + req.Model} {
				if found, ok := db.Get(name); ok {
					info, id = found, found.ID
					break
				}
			}
		}
	}
	if info != nil && info.Capabilities.ResponseSchema && models.LacksAnswerSchemas(id) {
		corrected := *info
		corrected.Capabilities.ResponseSchema = false
		info = &corrected
	}
	if own := orgdb.Override(orgCfg, rc.Provider, rc.Model); own != nil {
		return orgdb.Apply(info, id, own)
	}
	return info
}

// schemaRootFits is false for a schema that is too large to be read, and for one
// whose answer is no object. OpenAI and the providers with its API refuse such a
// one; Gemini takes it.
func schemaRootFits(raw json.RawMessage, model string) bool {
	schema := models.ReadSchema(raw)
	if schema == nil {
		return false
	}
	kind := schema.Field("type")
	return strings.Contains(model, "gemini-") || kind != nil && string(kind.Raw) == `"object"`
}
