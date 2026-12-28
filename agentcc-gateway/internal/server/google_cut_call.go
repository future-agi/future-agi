package server

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// withOpenCut is resp for a client in Google's format, which gets no call that was cut off.
// Anthropic and Bedrock give the arguments of a call as an object. When their answer ended
// at its limit in a call, that object holds the parameters that came whole, and nothing in
// it says that one is missing. So the arguments of the last call are left open here, as the
// other providers give a cut call, and the translation leaves the call out. When something
// follows the call in the answer, it was whole (CallsWhole) and stays. resp itself does not
// change: the log and the cache have it too.
func withOpenCut(rc *models.RequestContext, resp *models.ChatCompletionResponse) *models.ChatCompletionResponse {
	switch rc.ChatRoute {
	case models.RouteMessages, models.RouteMiniMax, models.RouteBedrock:
	default:
		return resp
	}
	if resp == nil || resp.CallsWhole || len(resp.Choices) == 0 || resp.Choices[0].FinishReason != "length" || len(resp.Choices[0].Message.ToolCalls) == 0 {
		return resp
	}
	open := *resp
	open.Choices = slices.Clone(resp.Choices)
	calls := slices.Clone(resp.Choices[0].Message.ToolCalls)
	calls[len(calls)-1].Function.Arguments = "{"
	open.Choices[0].Message.ToolCalls = calls
	return &open
}
