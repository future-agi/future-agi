package mcp

// hookScanDescriptions is a tools/list step (chain.go).
const hookScanDescriptions = "scanDescriptions"

// scanDescriptions runs Deps.Scanner.ScanList over cc.ToolList so poisoned tool
// descriptions can be dropped (block) or annotated with scan warnings (warn).
// Keep observeHook as its first statement.
func scanDescriptions(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookScanDescriptions)
	if len(cc.ToolList) == 0 {
		return nil
	}
	cc.ToolList = s.Deps().Scanner.ScanList(cc, cc.ToolList)
	return nil
}
