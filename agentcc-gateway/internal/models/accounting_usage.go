package models

// SnapshotAccountingUsage keeps typed usage counters independently of a body
// that safety policy may reject. Provider extras and raw detail blobs are
// excluded: they are not billing authority and can contain arbitrary content.
func SnapshotAccountingUsage(source *Usage) *Usage {
	if source == nil {
		return nil
	}
	parsed := *source
	parsed.ParseDetails()
	result := &Usage{
		Estimated:                parsed.Estimated,
		usageDecoded:             parsed.usageDecoded,
		promptReported:           parsed.promptReported,
		completionReported:       parsed.completionReported,
		costContested:            parsed.costContested,
		outputPending:            parsed.outputPending,
		completionFloor:          parsed.completionFloor,
		PromptTokens:             parsed.PromptTokens,
		CompletionTokens:         parsed.CompletionTokens,
		TotalTokens:              parsed.TotalTokens,
		CacheCreationInputTokens: parsed.CacheCreationInputTokens,
		HalfDayWriteTokens:       parsed.HalfDayWriteTokens,
		PromptDetails:            parsed.PromptDetails,
		CompletionDetails:        parsed.CompletionDetails,
		CostDecimal:              parsed.CostDecimal,
	}
	if cached := parsed.CachedTokens(); cached > 0 {
		result.PromptDetails.CachedTokens = cached
		result.PromptTokensDetails = CachedTokensDetails(cached)
	} else if parsed.PromptDetails.CachedTokens > 0 {
		result.PromptTokensDetails = CachedTokensDetails(parsed.PromptDetails.CachedTokens)
	}
	if parsed.CacheCreation != nil {
		cc := *parsed.CacheCreation
		result.CacheCreation = &cc
	}
	if parsed.ServerToolUse != nil {
		stu := *parsed.ServerToolUse
		result.ServerToolUse = &stu
	}
	if parsed.Cost != nil {
		c := *parsed.Cost
		result.Cost = &c
	}
	if parsed.IsByok != nil {
		b := *parsed.IsByok
		result.IsByok = &b
	}
	if parsed.CostDetails != nil {
		cd := *parsed.CostDetails
		if cd.UpstreamInferenceCost != nil {
			v := *cd.UpstreamInferenceCost
			cd.UpstreamInferenceCost = &v
		}
		if cd.UpstreamInferencePromptCost != nil {
			v := *cd.UpstreamInferencePromptCost
			cd.UpstreamInferencePromptCost = &v
		}
		if cd.UpstreamInferenceCompletionsCost != nil {
			v := *cd.UpstreamInferenceCompletionsCost
			cd.UpstreamInferenceCompletionsCost = &v
		}
		result.CostDetails = &cd
	}
	return result
}

func embeddingUsageSnapshot(usage *EmbeddingUsage) *Usage {
	if usage == nil {
		return nil
	}
	prompt, zero := usage.PromptTokens, 0
	snap := NewUsage(&prompt, &zero)
	if usage.TotalTokens > 0 {
		snap.TotalTokens = usage.TotalTokens
	}
	return snap
}

// CaptureProviderUsage snapshots incurred provider usage counters before any
// post-stage policy or guardrail can remove the response payload. It copies
// counters only, never response text, embedding vectors, or raw extras.
func (rc *RequestContext) CaptureProviderUsage() {
	if rc == nil || rc.ProviderUsage != nil {
		return
	}
	if rc.Response != nil && rc.Response.Usage != nil {
		rc.ProviderUsage = SnapshotAccountingUsage(rc.Response.Usage)
	} else if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
		rc.ProviderUsage = embeddingUsageSnapshot(rc.EmbeddingResponse.Usage)
	}
}

// UsageForAccounting returns incurred usage for billing, rate limits, logs,
// traces, and metrics. Direct plugin callers that do not run through the
// pipeline engine still fall back to response or withheld usage.
func (rc *RequestContext) UsageForAccounting() *Usage {
	if rc == nil {
		return nil
	}
	if rc.ProviderUsage != nil {
		return rc.ProviderUsage
	}
	if rc.Response != nil && rc.Response.Usage != nil {
		return rc.Response.Usage
	}
	if rc.WithheldUsage != nil {
		return rc.WithheldUsage
	}
	if rc.EmbeddingResponse != nil && rc.EmbeddingResponse.Usage != nil {
		return embeddingUsageSnapshot(rc.EmbeddingResponse.Usage)
	}
	return nil
}
