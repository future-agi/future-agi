package modeldb

import (
	_ "embed"
	"log"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

//go:embed litellm.json
var liteLLMData []byte

var BundledModels map[string]*ModelInfo
var bundledZero = make(priceDeclarations)

func init() {
	var err error
	BundledModels, err = loadLiteLLM(liteLLMData, false, bundledZero)
	if err != nil {
		log.Fatalf("failed to parse embedded litellm pricing data: %v", err)
	}
	addDecisionModels(BundledModels)
	addFrontierModels(BundledModels)
	addMiniMaxModels(BundledModels)
	models.TakesPictures = takesPictures
}

// takesPictures reads the table that is in force, so a model that comes with a
// refresh of the catalogue counts at once.
func takesPictures(id string) bool {
	table := BaseModels()
	for _, name := range []string{id, id[strings.IndexByte(id, '/')+1:], id[strings.LastIndexByte(id, '/')+1:]} {
		if info := table[name]; info != nil {
			return info.Capabilities.Vision
		}
	}
	return false
}

func addMiniMaxModels(models map[string]*ModelInfo) {
	minimaxM3 := models["minimax/MiniMax-M3"]
	if minimaxM3 == nil {
		minimaxM3 = &ModelInfo{ID: "minimax/MiniMax-M3", Capabilities: CapabilityFlags{
			FunctionCallingUnstated: true, ResponseSchemaUnstated: true}}
		models["minimax/MiniMax-M3"] = minimaxM3
	}
	minimaxM3.Provider = "minimax"
	minimaxM3.Mode = ModeChat
	minimaxM3.MaxInputTokens = 1_000_000
	// Standard pricing up to 512k context; the flat pricing schema does not
	// represent long-context or priority tiers.
	minimaxM3.Pricing.InputPerToken = 0.3e-6
	minimaxM3.Pricing.OutputPerToken = 1.2e-6
	minimaxM3.Pricing.CachedInputPerToken = 0.06e-6
	minimaxM3.Capabilities.Vision = true
	minimaxM3.Capabilities.Streaming = true
	minimaxM3.Capabilities.PromptCaching = true
	minimaxM3.Capabilities.Reasoning = true

	// The list's own entry stays as it is; only what it leaves out is added.
	minimaxM31Flash := models["minimax/MiniMax-M3.1-Flash"]
	if minimaxM31Flash == nil {
		minimaxM31Flash = &ModelInfo{
			ID:             "minimax/MiniMax-M3.1-Flash",
			Provider:       "minimax",
			Mode:           ModeChat,
			MaxInputTokens: 1_000_000,
			Pricing: PricingInfo{
				InputPerToken:       0.15e-6,
				OutputPerToken:      0.60e-6,
				CachedInputPerToken: 0.015e-6,
			},
			Capabilities: CapabilityFlags{
				Vision:                 true,
				Streaming:              true,
				PromptCaching:          true,
				Reasoning:              true,
				FunctionCalling:        true,
				ResponseSchemaUnstated: true,
			},
		}
		models["minimax/MiniMax-M3.1-Flash"] = minimaxM31Flash
	}
	if minimaxM31Flash.MaxOutputTokens == 0 {
		minimaxM31Flash.MaxOutputTokens = 524_288
	}
	minimaxM31Flash.Capabilities.SystemMessages = true

	minimaxM27 := models["minimax/MiniMax-M2.7"]
	if minimaxM27 == nil {
		// What is not known here is not stated: a "no" would refuse the request.
		minimaxM27 = &ModelInfo{ID: "minimax/MiniMax-M2.7", Capabilities: CapabilityFlags{
			FunctionCalling: true, VisionUnstated: true, ResponseSchemaUnstated: true}}
		models["minimax/MiniMax-M2.7"] = minimaxM27
	}
	minimaxM27.Provider = "minimax"
	minimaxM27.Mode = ModeChat
	minimaxM27.MaxInputTokens = 204800
	minimaxM27.Pricing.InputPerToken = 0.3e-6
	minimaxM27.Pricing.OutputPerToken = 1.2e-6
	minimaxM27.Pricing.CachedInputPerToken = 0.06e-6
	minimaxM27.Capabilities.Streaming = true
	minimaxM27.Capabilities.PromptCaching = true
	minimaxM27.Capabilities.Reasoning = true
}
