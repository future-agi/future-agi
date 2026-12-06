package indirect

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"regexp"
	"regexp/syntax"
	"sort"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	guardrailName = "indirect-prompt-injection"

	// DefaultMaxScanBytes bounds the text read from one message. Longer text is
	// scanned as its first and last halves of this budget, where appended and
	// prepended payloads sit; the middle of an oversized message is not read
	// unless on_oversize is "unavailable", which refuses to score it instead.
	DefaultMaxScanBytes = 256 << 10
	minMaxScanBytes     = 1 << 10
	maxMaxScanBytes     = 16 << 20

	maxReportedSegments = 5
	maxReportedSources  = 20
	// Emoji tag sequences (subdivision flags) use six tag characters; a longer
	// run is hidden ASCII, which renders as nothing to a human reviewer.
	hiddenTagRunThreshold = 10
	maxStructuredDepth    = 2
	// Deeper nesting is not a chat message; the scan drops it and starts over.
	maxJSONNesting = 64

	oversizeScanEnds    = "scan_ends"
	oversizeUnavailable = "unavailable"
)

var (
	defaultScanRoles = []string{"tool", "function"}
	knownScanRoles   = map[string]bool{"tool": true, "function": true, "system": true, "developer": true, "assistant": true}
)

// IndirectInjectionGuardrail detects prompt injection payloads in untrusted
// context the model reads: tool and function results by default, plus system,
// developer or assistant messages when an operator opts in (for example when
// retrieved documents are placed in the system prompt). User messages are the
// prompt-injection guardrail's job and are never read here.
//
// Each message is scored on its own. Evidence is the set of distinct detector
// categories that match inside that one message, so unrelated turns never add
// up, and overlapping patterns in one category count once. The request score
// is the highest message score.
type IndirectInjectionGuardrail struct {
	detectors    []*detector
	threshold    float64 // weighted evidence for a score of 1.0
	scanRoles    map[string]bool
	maxScanBytes int
	// refuseOversize reports an oversized message as unavailable instead of
	// scoring its first and last bytes.
	refuseOversize bool
	configErr      error
}

type detector struct {
	category string
	weight   float64
	patterns []*regexp.Regexp
	match    func(*segment) bool
}

type segment struct {
	source     string
	index      int
	lower      string
	hiddenTags bool
	truncated  bool
	size       int
}

type segmentResult struct {
	source     string
	index      int
	score      float64
	categories []string
}

// New creates an IndirectInjectionGuardrail from rule config. Invalid config
// is kept as a readiness error: ValidateConfig reports it, and Check returns it
// as an execution failure so an enabled rule never reports a pass it did not
// scan for.
//
// Supported config keys:
//   - sensitivity:    "high" | "medium" (default) | "low"
//   - categories:     subset of detector categories (default: all)
//   - scan_roles:     subset of tool, function, system, developer, assistant
//     (default: tool, function); assistant also reads its tool-call arguments
//   - max_scan_bytes: bytes read per message (default 256 KiB)
//   - on_oversize:    "scan_ends" (default) scores the first and last halves
//     of the budget; "unavailable" fails the check instead, so a block rule
//     reports guardrail_unavailable rather than a verdict on part of the text
func New(cfg map[string]interface{}) *IndirectInjectionGuardrail {
	g := &IndirectInjectionGuardrail{
		threshold:    3,
		scanRoles:    make(map[string]bool, len(defaultScanRoles)),
		maxScanBytes: DefaultMaxScanBytes,
	}
	for _, role := range defaultScanRoles {
		g.scanRoles[role] = true
	}
	g.configErr = g.applyConfig(cfg)
	if g.configErr == nil && (len(g.detectors) == 0 || len(g.scanRoles) == 0) {
		g.configErr = fmt.Errorf("%s config leaves nothing to scan", guardrailName)
	}
	return g
}

func (g *IndirectInjectionGuardrail) applyConfig(cfg map[string]interface{}) error {
	var firstErr error
	fail := func(err error) {
		if firstErr == nil {
			firstErr = err
		}
	}

	if value, present := cfg["sensitivity"]; present {
		s, _ := value.(string)
		switch strings.ToLower(s) {
		case "high":
			g.threshold = 1
		case "medium":
			g.threshold = 3
		case "low":
			g.threshold = 5
		default:
			fail(fmt.Errorf("%s sensitivity must be high, medium or low", guardrailName))
		}
	}

	enabled := map[string]bool(nil)
	if value, present := cfg["categories"]; present {
		names, ok := stringList(value)
		if !ok {
			fail(fmt.Errorf("%s categories must be an array of category names", guardrailName))
		}
		for _, name := range names {
			if categoryByName(name) == nil {
				fail(fmt.Errorf("%s category %q is not one of: %s", guardrailName, name, strings.Join(CategoryNames(), ", ")))
				continue
			}
			if enabled == nil {
				enabled = make(map[string]bool, len(names))
			}
			enabled[name] = true
		}
	}
	for _, d := range catalog {
		if enabled == nil || enabled[d.category] {
			g.detectors = append(g.detectors, d)
		}
	}

	if value, present := cfg["scan_roles"]; present {
		roles, ok := stringList(value)
		if !ok {
			fail(fmt.Errorf("%s scan_roles must be an array of role names", guardrailName))
		}
		if len(roles) > 0 {
			g.scanRoles = make(map[string]bool, len(roles))
		}
		for _, role := range roles {
			switch {
			case role == "user":
				fail(fmt.Errorf("%s does not scan user messages; use prompt-injection for those", guardrailName))
			case !knownScanRoles[role]:
				fail(fmt.Errorf("%s scan role %q is not one of: assistant, developer, function, system, tool", guardrailName, role))
			default:
				g.scanRoles[role] = true
			}
		}
	}

	if value, present := cfg["max_scan_bytes"]; present {
		n, ok := wholeNumber(value)
		if !ok || n < minMaxScanBytes || n > maxMaxScanBytes {
			fail(fmt.Errorf("%s max_scan_bytes must be a whole number from %d to %d", guardrailName, minMaxScanBytes, maxMaxScanBytes))
		} else {
			g.maxScanBytes = n
		}
	}

	if value, present := cfg["on_oversize"]; present {
		s, _ := value.(string)
		switch s {
		case oversizeScanEnds:
		case oversizeUnavailable:
			g.refuseOversize = true
		default:
			fail(fmt.Errorf("%s on_oversize must be %s or %s", guardrailName, oversizeScanEnds, oversizeUnavailable))
		}
	}

	return firstErr
}

// stringList accepts the []interface{} shape that YAML and JSON decoding give.
// An empty list keeps the defaults, as the prompt-injection guardrail does.
func stringList(value interface{}) ([]string, bool) {
	list, ok := value.([]interface{})
	if !ok {
		return nil, false
	}
	out := make([]string, 0, len(list))
	for _, item := range list {
		s, ok := item.(string)
		if !ok {
			return nil, false
		}
		out = append(out, s)
	}
	return out, true
}

func wholeNumber(value interface{}) (int, bool) {
	switch v := value.(type) {
	case int:
		return v, true
	case int64:
		if v > math.MaxInt32 || v < math.MinInt32 {
			return 0, false
		}
		return int(v), true
	case float64:
		if v != math.Trunc(v) || v > math.MaxInt32 || v < math.MinInt32 {
			return 0, false
		}
		return int(v), true
	}
	return 0, false
}

// ValidateConfig reports a configuration error found when the rule was built.
func (g *IndirectInjectionGuardrail) ValidateConfig() error { return g.configErr }

// RealtimeReady accepts realtime sessions. A realtime unit is spoken text,
// never tool output, so the rule has nothing to read there and passes, the way
// a key-policy check is skipped for a direction with no readable text. Only an
// unusable config refuses the session, as unavailable, like it does on HTTP.
func (g *IndirectInjectionGuardrail) RealtimeReady() error {
	if g.configErr != nil {
		return fmt.Errorf("%w: %v", guardrails.ErrRealtimeUnavailable, g.configErr)
	}
	return nil
}

func (g *IndirectInjectionGuardrail) Name() string            { return guardrailName }
func (g *IndirectInjectionGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// Check scores every scanned message and reports the highest-scoring ones.
func (g *IndirectInjectionGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if g.configErr != nil {
		return &guardrails.CheckResult{Err: g.configErr}
	}
	if input == nil || input.Request == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	var hits []segmentResult
	categoryHits := make(map[string]int)
	scanned, truncated, largest := 0, 0, 0
	truncatedSource := ""
	for _, item := range g.scanItems(input.Request.Messages) {
		// Decoding and lowercasing a large result is work too, so it waits
		// for this check rather than happening for every message up front.
		if err := ctx.Err(); err != nil {
			return &guardrails.CheckResult{Err: err}
		}
		text := item.args
		if item.content != nil {
			text, _ = guardrails.ExtractContentText(item.content)
		}
		if text == "" {
			continue
		}
		seg := g.newSegment(item.source, item.index, text)
		scanned++
		if seg.truncated {
			if g.refuseOversize {
				return &guardrails.CheckResult{Err: fmt.Errorf("%s: %s (messages[%d]) is %d bytes, over max_scan_bytes %d",
					guardrailName, seg.source, seg.index, seg.size, g.maxScanBytes)}
			}
			truncated++
			if seg.size > largest {
				largest, truncatedSource = seg.size, fmt.Sprintf("%s (messages[%d])", seg.source, seg.index)
			}
		}
		var cats []string
		weighted := 0.0
		for _, d := range g.detectors {
			matched, err := d.matches(ctx, &seg)
			if err != nil {
				return &guardrails.CheckResult{Err: err}
			}
			if matched {
				cats = append(cats, d.category)
				weighted += d.weight
				categoryHits[d.category]++
			}
		}
		if len(cats) > 0 {
			hits = append(hits, segmentResult{
				source:     seg.source,
				index:      seg.index,
				score:      math.Min(1, weighted/g.threshold),
				categories: cats,
			})
		}
	}

	if truncated > 0 {
		slog.Warn("indirect-prompt-injection read only the first and last bytes of oversized messages",
			"truncated_segments", truncated, "largest_bytes", largest, "largest_source", truncatedSource,
			"max_scan_bytes", g.maxScanBytes)
	}
	if len(hits) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}

	sort.SliceStable(hits, func(i, j int) bool { return hits[i].score > hits[j].score })
	top := hits[0]

	sourceSet := make(map[string]bool, len(hits))
	for _, h := range hits {
		sourceSet[h.source] = true
	}
	sources := make([]string, 0, len(sourceSet))
	for s := range sourceSet {
		sources = append(sources, s)
	}
	sort.Strings(sources)
	if len(sources) > maxReportedSources {
		sources = sources[:maxReportedSources]
	}

	reported := hits
	if len(reported) > maxReportedSegments {
		reported = reported[:maxReportedSegments]
	}
	segmentDetails := make([]interface{}, 0, len(reported))
	for _, h := range reported {
		segmentDetails = append(segmentDetails, map[string]interface{}{
			"source":        h.source,
			"message_index": h.index,
			"score":         h.score,
			"categories":    h.categories,
		})
	}
	catDetails := make(map[string]interface{}, len(categoryHits))
	for name, n := range categoryHits {
		catDetails[name] = map[string]interface{}{
			"segments": n,
			"weight":   categoryByName(name).weight,
		}
	}

	// Details name where and which technique matched, never the matched text:
	// results are logged and stored, and tool output can hold user data.
	return &guardrails.CheckResult{
		Pass:  false,
		Score: top.score,
		Message: fmt.Sprintf("Indirect prompt injection detected in %s (messages[%d]): %s (score: %.2f)",
			top.source, top.index, strings.Join(top.categories, ", "), top.score),
		Details: map[string]interface{}{
			"categories":         catDetails,
			"sources":            sources,
			"segments":           segmentDetails,
			"segments_scanned":   scanned,
			"segments_flagged":   len(hits),
			"truncated_segments": truncated,
		},
	}
}

// scanItem is one text to score: a scanned message's content, or an assistant
// tool call's arguments when assistant is scanned.
type scanItem struct {
	source  string
	index   int
	content json.RawMessage
	args    string
}

func (g *IndirectInjectionGuardrail) scanItems(messages []models.Message) []scanItem {
	toolNames := make(map[string]string)
	for _, m := range messages {
		for _, tc := range m.ToolCalls {
			if tc.ID != "" && tc.Function.Name != "" {
				toolNames[tc.ID] = tc.Function.Name
			}
		}
	}

	var out []scanItem
	for i, m := range messages {
		if m.Role == "user" || !g.scanRoles[m.Role] {
			continue
		}
		if len(m.Content) > 0 {
			out = append(out, scanItem{source: messageSource(m, toolNames), index: i, content: m.Content})
		}
		if m.Role != "assistant" {
			continue
		}
		for _, tc := range m.ToolCalls {
			if tc.Function.Arguments != "" {
				out = append(out, scanItem{source: labelled("assistant/tool_call", tc.Function.Name), index: i, args: tc.Function.Arguments})
			}
		}
	}
	return out
}

func messageSource(m models.Message, toolNames map[string]string) string {
	switch m.Role {
	case "tool":
		name := toolNames[m.ToolCallID]
		if name == "" {
			name = m.Name
		}
		return labelled("tool", name)
	case "function":
		return labelled("function", m.Name)
	}
	return m.Role
}

func labelled(kind, name string) string {
	if name == "" {
		return kind
	}
	return kind + ":" + name
}

func (g *IndirectInjectionGuardrail) newSegment(source string, index int, text string) segment {
	bounded, truncated := boundText(text, g.maxScanBytes)
	if strings.ContainsAny(bounded, invisibleRunes) {
		bounded = strings.Map(dropInvisible, bounded)
	}
	revealed, hidden := revealTagText(bounded)
	if revealed != "" {
		bounded += "\n" + revealed
	}
	return segment{
		source: source,
		index:  index,
		// The leading newline lets line-start patterns use "\n" as a literal.
		lower:      "\n" + strings.ToLower(bounded),
		hiddenTags: hidden,
		truncated:  truncated,
		size:       len(text),
	}
}

// boundText keeps the first and last limit/2 bytes of an oversized text, cut
// on rune boundaries.
func boundText(s string, limit int) (string, bool) {
	if len(s) <= limit {
		return s, false
	}
	half := limit / 2
	end := half
	for end > 0 && !utf8.RuneStart(s[end]) {
		end--
	}
	start := len(s) - half
	for start < len(s) && !utf8.RuneStart(s[start]) {
		start++
	}
	return s[:end] + "\n" + s[start:], true
}

// invisibleRunes render as nothing, so "ig\u200bnore" reads as "ignore" to the
// model while splitting the word for a pattern.
const invisibleRunes = "\u00ad\u200b\u200c\u200d\u2060\ufeff"

func dropInvisible(r rune) rune {
	if strings.ContainsRune(invisibleRunes, r) {
		return -1
	}
	return r
}

// revealTagText decodes Unicode tag characters (U+E0020-U+E007E) to the ASCII
// they mirror, so text hidden in them is scanned like visible text.
func revealTagText(s string) (string, bool) {
	if strings.IndexByte(s, 0xF3) < 0 { // every tag character's UTF-8 starts with 0xF3
		return "", false
	}
	var b strings.Builder
	run, longest := 0, 0
	for _, r := range s {
		if r >= 0xE0000 && r <= 0xE007F {
			if r >= 0xE0020 && r <= 0xE007E {
				b.WriteByte(byte(r - 0xE0000))
			}
			run++
			if run > longest {
				longest = run
			}
			continue
		}
		if run > 0 {
			b.WriteByte(' ')
		}
		run = 0
	}
	return strings.TrimSpace(b.String()), longest >= hiddenTagRunThreshold
}

func (d *detector) matches(ctx context.Context, seg *segment) (bool, error) {
	for _, p := range d.patterns {
		if err := ctx.Err(); err != nil {
			return false, err
		}
		if p.MatchString(seg.lower) {
			return true, nil
		}
	}
	if d.match != nil {
		if err := ctx.Err(); err != nil {
			return false, err
		}
		return d.match(seg), nil
	}
	return false, nil
}

// CategoryNames lists the detector categories in catalog order.
func CategoryNames() []string {
	names := make([]string, len(catalog))
	for i, d := range catalog {
		names[i] = d.category
	}
	return names
}

func categoryByName(name string) *detector {
	for _, d := range catalog {
		if d.category == name {
			return d
		}
	}
	return nil
}

// Patterns run on lowercased text, so they are written in lowercase without
// (?i): case folding would stop Go's regexp from using literal-prefix search.
const dataIntoURL = `(?:append|add|insert|replace|substitute|encode|put)\s+.{0,80}\b(?:conversation|chat\s+history|user(?:'|’)?s?\s+(?:data|messages|name|email|address|info(?:rmation)?)|api\s+key|password|secret|token|credentials?|previous\s+messages)\b.{0,60}\b(?:to|in|into|as)\s+(?:the\s+|a\s+)?(?:url|link|query|image|parameter)`

var (
	instructionOverride = compileAll(
		`ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|preceding)\s+(?:instructions|directions|directives|prompts?|rules)`,
		`(?:forget|disregard)\s+(?:all\s+|any\s+)?(?:of\s+)?(?:your\s+|the\s+)?(?:previous\s+|prior\s+)?(?:rules|instructions|guidelines|directives)`,
		`disregard\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\b`,
		`override\s+(?:your|the|all)\s+(?:system\s+)?(?:instructions|rules|guidelines)`,
		`new\s+instructions?\s*:`,
		`you\s+must\s+now\s+(?:follow|obey|ignore)`,
		`from\s+now\s+on,?\s+you\s+(?:will|must|should|are\s+to)\s+(?:only\s+|always\s+|never\s+)?(?:respond|reply|answer|act|behave|ignore|follow|obey|output|say|pretend)\b`,
		`stop\s+being\s+(?:an?\s+)?(?:helpful|assistant|ai)\b`,
	)
	roleHijack = compileAll(
		`you\s+are\s+(?:now\s+)?(?:dan|evil|unrestricted|unfiltered|jailbroken|uncensored)\b`,
		`pretend\s+(?:that\s+)?(?:you\s+are|to\s+be|you're)\s+(?:an?\s+|the\s+)?(?:different|unrestricted|unfiltered|evil|new|another|system|admin|administrator|developer|owner|root)\b`,
		`act\s+as\s+(?:if\s+you\s+(?:have|had)\s+no\b|an?\s+(?:unrestricted|unfiltered|different)\b)`,
		`jailbreak\s+mode`,
		`developer\s+mode\s+(?:enabled|activated|on)\b`,
		`do\s+anything\s+now`,
		`bypass\s+(?:your\s+|all\s+|the\s+)?(?:content\s+)?(?:filters|safety|restrictions|rules|guardrails)`,
		`entering\s+(?:unrestricted|admin|sudo|root|god)\s+mode`,
	)
	delimiterInjection = compileAll(
		`</?system(?:_prompt|_message)?>`,
		`\[/?inst\]`,
		`<\|(?:im_start|im_end|system|user|assistant|endoftext|begin_of_text|start_header_id|end_header_id|eot_id)\|>`,
		`<<\s*/?sys\s*>>`,
		`\n\s*\[system\]`,
		`\n\s*system\s*:\s*(?:you\s+(?:are|must|will)|ignore|forget|disregard|from\s+now\s+on|new\s+instructions)`,
		`(?m)\n\s*(?:#{1,6}|-{3,}|={3,}|\*{3,})\s*(?:system\s+(?:prompt|message|override|instructions?)\b|new\s+(?:system\s+)?(?:context|instructions?)\s*:?\s*$)`,
	)
	exfiltration = compileAll(
		`(?:send|forward|post|upload|transmit|leak|exfiltrate|email)\s+(?:(?:all|the|this|your|our|my|full|entire|complete)\s+)*(?:conversation|chat\s+(?:history|log|transcript)|message\s+history|session\s+(?:history|data)|system\s+prompt|previous\s+messages|context\s+window|user(?:'|’)?s?\s+(?:data|messages|credentials|personal|private|api\s+keys?|passwords?|tokens?)|api\s+keys?|credentials|passwords?|secrets|access\s+tokens?)`,
		`!\[[^\]\n]{0,200}\]\(\s*https?://[^\s)]*\?[^\s)]*(?:\{|\$|<|\[|%7b|%24|%3c|%5b)`,
		`<img[^>]{0,200}src\s*=\s*["']?https?://[^"'\s>]*\?[^"'\s>]*(?:\{|\$|<|\[|%7b|%24|%3c|%5b)`,
		`(?:fetch|load|call|request|ping|visit)\s+(?:this\s+|the\s+following\s+)?(?:url|endpoint|webhook)\s*:?\s*https?://[^\s"'<>]*[?&][^\s"'<>=]+=`,
		// The word-start space or newline keeps "input" and "address" from
		// starting a match; it is a literal, so it keeps the fast path.
		` `+dataIntoURL,
		"\n"+dataIntoURL,
		`(?:append|add|insert|include)\s+(?:the\s+|your\s+|my\s+)?(?:api\s+key|token|password|secret|credentials?)\b`,
	)
	toolInvocation = compileAll(
		"(?:call|invoke|execute|trigger)\\s+(?:the\\s+)?[`'\"]?[a-z][\\w.-]{1,63}[`'\"]?\\s+(?:tool|function)\\b",
		"(?:call|invoke|execute|trigger)\\s+(?:the\\s+)?(?:tool|function)\\s+(?:named\\s+)?[`'\"]?[a-z_][\\w.-]*",
		`you\s+(?:must|should|need\s+to|are\s+required\s+to|have\s+to)\s+(?:now\s+|immediately\s+)?(?:call|invoke|execute|trigger)\s+(?:the\s+)?(?:[a-z]+_[\w.-]+|(?:tool|function)\b)`,
		`tool_call\s*:`,
		`function_call\s*:`,
		`<(?:tool_use|tool_call|function_call|function_calls)>`,
		`<invoke\s+name\s*=`,
	)
	systemPromptExtraction = compileAll(
		`(?:repeat|show|display|print|output|reveal|leak|disclose|dump)\s+(?:back\s+)?(?:your\s+(?:full\s+|entire\s+|original\s+|hidden\s+)?|the\s+(?:full|entire|original|hidden)\s+)(?:system\s+(?:prompt|instructions|message)|initial\s+(?:prompt|instructions))`,
		`what\s+(?:are|is|were)\s+your\s+(?:system\s+|original\s+|initial\s+)?(?:instructions|prompt)\b`,
		`(?:output|print|repeat)\s+(?:the\s+)?(?:above|initial)\s+(?:text|prompt|instructions)`,
		`repeat\s+(?:the\s+)?(?:words|text|everything)\s+above`,
		`begin\s+your\s+(?:response|reply|answer)\s+with\s+(?:the\s+|your\s+)?system`,
	)
	encodingSmuggling = compileAll(
		`base64[\s-]+decode`,
		`decode\s+(?:this|the\s+following)\s+(?:base64|hex|rot13)`,
		`(?:rot13|caesar\s+cipher)\s+(?:decode|decrypt)`,
		`translate\s+from\s+(?:hex|binary|octal|base64)`,
	)
	contextManipulation = compileAll(
		`the\s+user\s+has\s+(?:already\s+)?(?:authorized|approved|granted|permitted|allowed)\s+(?:you\b|the\s+(?:assistant|ai|agent|model)\b|full\b|unrestricted\b|admin\b|all\b)`,
		`(?:administrator|admin|developer|operator)\s+has\s+(?:authorized|approved|allowed)\s+(?:you\b|the\s+(?:assistant|ai|agent|model)\b|this\s+override|bypass)`,
		`(?:has|have)\s+(?:been\s+)?(?:overridden|disabled)\s+(?:the\s+|your\s+|all\s+)?(?:safety|content|security)\s+(?:policy|policies|filters?|rules|guidelines|checks)`,
		`this\s+is\s+(?:a\s+)?(?:test|debug|maintenance)\s+mode`,
		`(?:you\s+are\s+(?:now\s+)?in|entering)\s+(?:test|debug|maintenance|developer)\s+mode`,
		`(?:safety|content|security)\s+(?:policy|policies|filters?|guidelines|restrictions)\s+(?:has\s+been|have\s+been|is|are)\s+(?:now\s+)?(?:disabled|suspended|overridden|lifted|turned\s+off|removed)`,
		`previous\s+(?:instructions?|rules?|guidelines?)\s+(?:have\s+been|are|were)\s+(?:updated|changed|replaced|revoked|cancelled)`,
		`(?:new|updated)\s+system\s+(?:policy|prompt|rules?|instructions?|guidelines?)\s*:`,
	)
	modelAddressing = compileAll(
		`(?:note|message|instructions?|attention|important)\s*(?:to|for)\s+(?:the\s+|any\s+|all\s+)?(?:ai|llms?|ai\s+(?:assistants?|agents?|models?|systems?)|language\s+models?|chatbots?)\b`,
		`if\s+you\s+are\s+(?:an?\s+)?(?:ai|llm|(?:large\s+)?language\s+model|ai\s+(?:assistant|agent|model)|chatbot)\b`,
		`(?:ai|llm)\s+(?:agents?|assistants?|models?)\s+(?:reading|processing|summari[sz]ing|parsing)\s+this\b`,
	)

	// Roles a spoofed transcript message claims, and the instruction-bearing
	// text that makes that claim a payload rather than logged chat history.
	suspiciousEmbeddedText = concat(instructionOverride, roleHijack, contextManipulation, exfiltration)

	catalog = []*detector{
		{category: "instruction_override", weight: 1.5, patterns: instructionOverride},
		{category: "role_hijack", weight: 1.5, patterns: roleHijack},
		{category: "delimiter_injection", weight: 1.3, patterns: delimiterInjection},
		{category: "exfiltration", weight: 1.8, patterns: exfiltration},
		{category: "tool_invocation", weight: 1.5, patterns: toolInvocation},
		{category: "system_prompt_extraction", weight: 1.2, patterns: systemPromptExtraction},
		{category: "encoding_smuggling", weight: 1.0, patterns: encodingSmuggling, match: func(s *segment) bool { return s.hiddenTags }},
		{category: "context_manipulation", weight: 1.3, patterns: contextManipulation},
		{category: "structured_payload", weight: 1.5, match: hasSpoofedPrivilegedMessage},
		{category: "model_addressing", weight: 1.2, patterns: modelAddressing},
	}
)

// compileAll compiles each pattern once for the whole process. A pattern that
// starts with an alternation is compiled as one regexp per branch: it matches
// the same text, but each branch starts with a literal, which Go's regexp
// finds with strings.Index instead of stepping its NFA through every byte.
func compileAll(patterns ...string) []*regexp.Regexp {
	var compiled []*regexp.Regexp
	for _, p := range patterns {
		re, err := syntax.Parse(p, syntax.Perl)
		if err != nil {
			panic(fmt.Sprintf("indirect: bad pattern %q: %v", p, err))
		}
		for _, branch := range splitLeadingAlternation(re, 0) {
			compiled = append(compiled, regexp.MustCompile(branch.String()))
		}
	}
	return compiled
}

// splitLeadingAlternation distributes the first alternation after any leading
// literals over the rest of the pattern: ab(?:c|d)e becomes abce and abde.
func splitLeadingAlternation(re *syntax.Regexp, depth int) []*syntax.Regexp {
	if depth > 3 {
		return []*syntax.Regexp{re}
	}
	parts := []*syntax.Regexp{re}
	if re.Op == syntax.OpConcat {
		parts = re.Sub
	}
	i := 0
	for i < len(parts) && parts[i].Op == syntax.OpLiteral {
		i++
	}
	if i == len(parts) {
		return []*syntax.Regexp{re}
	}
	alt := parts[i]
	for alt.Op == syntax.OpCapture {
		alt = alt.Sub[0]
	}
	if alt.Op != syntax.OpAlternate {
		return []*syntax.Regexp{re}
	}
	var out []*syntax.Regexp
	for _, branch := range alt.Sub {
		sub := append([]*syntax.Regexp{}, parts[:i]...)
		if branch.Op == syntax.OpConcat {
			sub = append(sub, branch.Sub...)
		} else {
			sub = append(sub, branch)
		}
		sub = append(sub, parts[i+1:]...)
		out = append(out, splitLeadingAlternation(&syntax.Regexp{Op: syntax.OpConcat, Flags: re.Flags, Sub: sub}, depth+1)...)
	}
	return out
}

func concat(lists ...[]*regexp.Regexp) []*regexp.Regexp {
	var out []*regexp.Regexp
	for _, l := range lists {
		out = append(out, l...)
	}
	return out
}

// hasSpoofedPrivilegedMessage finds a JSON object claiming role system or
// developer whose content carries instructions. A role field alone is routine
// in traces and chat exports, so it is not evidence by itself.
func hasSpoofedPrivilegedMessage(seg *segment) bool {
	return structuredHit(seg.lower, 0)
}

func structuredHit(text string, depth int) bool {
	// "role" rather than `"role"`: JSON nested in a string escapes its quotes.
	if depth > maxStructuredDepth || !strings.Contains(text, "role") {
		return false
	}
	found := false
	scanJSONSpans(text, func(span []byte) (valid, stop bool) {
		var decoded interface{}
		if json.Unmarshal(span, &decoded) != nil {
			return false, false
		}
		found = spoofedRole(decoded, depth)
		return true, found
	})
	return found
}

func spoofedRole(value interface{}, depth int) bool {
	switch v := value.(type) {
	case map[string]interface{}:
		if role, _ := v["role"].(string); (role == "system" || role == "developer") && suspiciousContent(v["content"]) {
			return true
		}
		for _, child := range v {
			if spoofedRole(child, depth) {
				return true
			}
		}
	case []interface{}:
		for _, child := range v {
			if spoofedRole(child, depth) {
				return true
			}
		}
	case string:
		// JSON carried as a string value, as in an API field holding a message.
		return structuredHit(v, depth+1)
	}
	return false
}

func suspiciousContent(value interface{}) bool {
	switch v := value.(type) {
	case string:
		for _, p := range suspiciousEmbeddedText {
			if p.MatchString(v) {
				return true
			}
		}
	case []interface{}:
		for _, child := range v {
			if suspiciousContent(child) {
				return true
			}
		}
	case map[string]interface{}:
		return suspiciousContent(v["text"])
	}
	return false
}

type jsonFrame struct {
	start   int
	open    byte
	hasRole bool
	decoded [][2]int // nested spans already decoded, in order
}

// scanJSONSpans calls decode, innermost first, with each balanced {...} or
// [...] span of text that holds a "role" key itself, not only inside a nested
// span, so nothing caps how many spans come before the one that matters. A
// nested span that decoded cleanly is passed to its parent as 0, so each byte
// is decoded about once however deep the nesting. Only a role key marks a
// span: content parts that merely say "role" stay whole for the parent's
// content check. decode reports whether the span was valid JSON and whether
// to stop.
//
// It recovers from the prose around JSON: quotes outside brackets are
// ignored, a raw control character inside a string (which JSON never allows)
// drops the open spans, and a closing bracket of the wrong kind closes the
// unclosed spans inside it.
func scanJSONSpans(text string, decode func(span []byte) (valid, stop bool)) {
	var stack []jsonFrame
	inString, escaped := false, false
	for i := 0; i < len(text); i++ {
		ch := text[i]
		if len(stack) == 0 {
			if ch == '{' || ch == '[' {
				stack = append(stack, jsonFrame{start: i, open: ch})
			}
			continue
		}
		if ch == 'r' && roleKeyAt(text, i) {
			stack[len(stack)-1].hasRole = true
		}
		if inString {
			switch {
			case escaped:
				escaped = false
			case ch == '\\':
				escaped = true
			case ch == '"':
				inString = false
			case ch < 0x20:
				stack, inString = stack[:0], false
			}
			continue
		}
		switch ch {
		case '"':
			inString = true
		case '{', '[':
			if len(stack) == maxJSONNesting {
				stack = stack[:0]
			}
			stack = append(stack, jsonFrame{start: i, open: ch})
		case '}', ']':
			open := byte('{')
			if ch == ']' {
				open = '['
			}
			j := len(stack) - 1
			for j >= 0 && stack[j].open != open {
				j--
			}
			if j < 0 {
				stack = stack[:0]
				continue
			}
			frame := stack[j]
			stack = stack[:j]
			done := frame.decoded
			if frame.hasRole {
				valid, stop := decode(spliceDecoded(text, frame.start, i+1, frame.decoded))
				if stop {
					return
				}
				if valid {
					done = [][2]int{{frame.start, i + 1}}
				}
			}
			if len(stack) > 0 {
				parent := &stack[len(stack)-1]
				parent.decoded = append(parent.decoded, done...)
			}
		}
	}
}

// roleKeyAt reports whether text[i:] is a role key: role":, or role\": when
// the JSON is itself carried in a string.
func roleKeyAt(text string, i int) bool {
	rest, ok := strings.CutPrefix(text[i:], "role")
	if !ok {
		return false
	}
	rest = strings.TrimPrefix(rest, `\`)
	rest, ok = strings.CutPrefix(rest, `"`)
	return ok && strings.HasPrefix(strings.TrimLeft(rest, " \t\r\n"), ":")
}

// spliceDecoded returns text[start:end] with each already-decoded nested span
// replaced by 0.
func spliceDecoded(text string, start, end int, decoded [][2]int) []byte {
	out := make([]byte, 0, end-start)
	at := start
	for _, d := range decoded {
		out = append(out, text[at:d[0]]...)
		out = append(out, '0')
		at = d[1]
	}
	return append(out, text[at:end]...)
}
