package metrics

import (
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Registry holds all Prometheus-compatible metrics.
type counterFuncEntry struct {
	help string
	fn   func() int64
}

type Registry struct {
	startTime    time.Time
	counters     sync.Map // name → *CounterVec
	counterFuncs sync.Map // name → *counterFuncEntry
	histograms   sync.Map // name → *Histogram
	gauges       sync.Map // name -> *gauge
	gaugeVecs    sync.Map // name -> *GaugeVec

	collectorsMu sync.Mutex
	collectors   map[string]Collector
}

// Sample is one line of a collected Family: the family's name plus Suffix
// (a histogram's "_bucket", "_sum" or "_count"; "" otherwise), its labels and
// its value.
type Sample struct {
	Suffix string
	Labels map[string]string
	Value  float64
}

// Family is one metric a Collector reads at scrape time. Type is the
// exposition type: "gauge", "counter" or "histogram".
type Family struct {
	Name, Help, Type string
	Samples          []Sample
}

// Collector returns metrics whose values live elsewhere (another package's
// gauges and counters), read each time the registry renders.
type Collector func() []Family

// SetCollector installs collector under name, replacing any collector set
// under that name before, so installing one twice renders it once.
func (r *Registry) SetCollector(name string, collector Collector) {
	r.collectorsMu.Lock()
	defer r.collectorsMu.Unlock()
	if r.collectors == nil {
		r.collectors = make(map[string]Collector)
	}
	r.collectors[name] = collector
}

// NewRegistry creates a new metrics registry.
func NewRegistry() *Registry {
	r := &Registry{startTime: time.Now()}
	r.registerVideo()
	return r
}

// RegisterCounterFunc registers an unlabelled counter evaluated on scrape.
func (r *Registry) RegisterCounterFunc(name, help string, fn func() int64) {
	if name == "" || fn == nil {
		return
	}
	r.counterFuncs.Store(name, &counterFuncEntry{help: help, fn: fn})
}

// CounterInc increments a counter by 1.
func (r *Registry) CounterInc(name, help string, labels map[string]string) {
	r.CounterAdd(name, help, labels, 1)
}

// CounterAdd adds a value to a counter.
func (r *Registry) CounterAdd(name, help string, labels map[string]string, v int64) {
	if v <= 0 {
		return
	}
	raw, _ := r.counters.LoadOrStore(name, &CounterVec{help: help})
	cv := raw.(*CounterVec)
	key := labelsKey(labels)
	rawVal, _ := cv.values.LoadOrStore(key, &counterEntry{labels: labels})
	entry := rawVal.(*counterEntry)
	entry.value.Add(v)
}

// HistogramObserve records a value in a histogram.
func (r *Registry) HistogramObserve(name, help string, labels map[string]string, value float64) {
	raw, _ := r.histograms.LoadOrStore(name, newHistogram(help))
	h := raw.(*Histogram)
	h.observe(labels, value)
}

// Render outputs all metrics in Prometheus text exposition format.
func (r *Registry) Render() string {
	var b strings.Builder

	// Uptime gauge.
	uptime := time.Since(r.startTime).Seconds()
	b.WriteString("# HELP agentcc_uptime_seconds Seconds since gateway start\n")
	b.WriteString("# TYPE agentcc_uptime_seconds gauge\n")
	fmt.Fprintf(&b, "agentcc_uptime_seconds %.1f\n", uptime)

	// Counters sorted by name.
	var counterNames []string
	r.counters.Range(func(key, _ any) bool {
		counterNames = append(counterNames, key.(string))
		return true
	})
	sort.Strings(counterNames)

	for _, name := range counterNames {
		raw, _ := r.counters.Load(name)
		cv := raw.(*CounterVec)
		fmt.Fprintf(&b, "# HELP %s %s\n", name, cv.help)
		fmt.Fprintf(&b, "# TYPE %s counter\n", name)

		entries := cv.sortedEntries()
		for _, e := range entries {
			lbl := formatLabels(e.labels)
			if lbl == "" {
				fmt.Fprintf(&b, "%s %d\n", name, e.value.Load())
			} else {
				fmt.Fprintf(&b, "%s{%s} %d\n", name, lbl, e.value.Load())
			}
		}
	}

	// Histograms sorted by name.
	var histNames []string
	r.histograms.Range(func(key, _ any) bool {
		histNames = append(histNames, key.(string))
		return true
	})
	sort.Strings(histNames)

	for _, name := range histNames {
		raw, _ := r.histograms.Load(name)
		h := raw.(*Histogram)
		h.render(&b, name)
	}

	var fnNames []string
	r.counterFuncs.Range(func(key, _ any) bool {
		fnNames = append(fnNames, key.(string))
		return true
	})
	sort.Strings(fnNames)
	for _, name := range fnNames {
		raw, _ := r.counterFuncs.Load(name)
		cf := raw.(*counterFuncEntry)
		fmt.Fprintf(&b, "# HELP %s %s\n", name, cf.help)
		fmt.Fprintf(&b, "# TYPE %s counter\n", name)
		fmt.Fprintf(&b, "%s %d\n", name, cf.fn())
	}

	r.renderCollected(&b)
	r.renderGauges(&b)
	r.renderGaugeVecs(&b)
	return b.String()
}

// renderCollected writes every collector's families, collectors in name
// order.
func (r *Registry) renderCollected(b *strings.Builder) {
	r.collectorsMu.Lock()
	names := make([]string, 0, len(r.collectors))
	for name := range r.collectors {
		names = append(names, name)
	}
	sort.Strings(names)
	collectors := make([]Collector, len(names))
	for i, name := range names {
		collectors[i] = r.collectors[name]
	}
	r.collectorsMu.Unlock()

	for _, collect := range collectors {
		for _, f := range collect() {
			fmt.Fprintf(b, "# HELP %s %s\n", f.Name, f.Help)
			fmt.Fprintf(b, "# TYPE %s %s\n", f.Name, f.Type)
			for _, s := range f.Samples {
				b.WriteString(f.Name)
				b.WriteString(s.Suffix)
				if lbl := formatLabels(s.Labels); lbl != "" {
					b.WriteByte('{')
					b.WriteString(lbl)
					b.WriteByte('}')
				}
				b.WriteByte(' ')
				b.WriteString(formatValue(s.Value))
				b.WriteByte('\n')
			}
		}
	}
}

// formatValue writes v as an integer when it is one, else in the shortest
// form that reads back as v.
func formatValue(v float64) string {
	if v == math.Trunc(v) && math.Abs(v) < 1e15 {
		return strconv.FormatInt(int64(v), 10)
	}
	return strconv.FormatFloat(v, 'g', -1, 64)
}

// GaugeSet sets a labelled integer gauge to value.
func (r *Registry) GaugeSet(name, help string, labels map[string]string, value int64) {
	raw, _ := r.gaugeVecs.LoadOrStore(name, &GaugeVec{help: help})
	gv := raw.(*GaugeVec)
	key := labelsKey(labels)
	copied := make(map[string]string, len(labels))
	for k, v := range labels {
		copied[k] = v
	}
	rawVal, _ := gv.values.LoadOrStore(key, &counterEntry{labels: copied})
	entry := rawVal.(*counterEntry)
	entry.value.Store(value)
}

// StateStoreDurabilityMetric is the Prometheus gauge exported for Redis state-store durability.
const StateStoreDurabilityMetric = "agentcc_state_store_durable"

// RecordStateStoreDurability publishes agentcc_state_store_durable{store,reason}
// (1 for durable, 0 otherwise) for each dependent state store.
func (r *Registry) RecordStateStoreDurability(stores []string, reason string, durable bool) {
	const help = "Whether the shared Redis state store is configured with noeviction and AOF persistence (1=durable, 0=not durable)"
	gv := &GaugeVec{help: help}
	var val int64
	if durable {
		val = 1
	}
	if reason == "" {
		reason = "unknown"
	}
	for _, store := range stores {
		if store == "" {
			continue
		}
		labels := map[string]string{"store": store, "reason": reason}
		e := &counterEntry{labels: labels}
		e.value.Store(val)
		gv.values.Store(labelsKey(labels), e)
	}
	r.gaugeVecs.Store(StateStoreDurabilityMetric, gv)
}

// GaugeVec is a gauge with label dimensions.
type GaugeVec struct {
	help   string
	values sync.Map // labelsKey -> *counterEntry
}

func (gv *GaugeVec) sortedEntries() []*counterEntry {
	var entries []*counterEntry
	gv.values.Range(func(_, val any) bool {
		entries = append(entries, val.(*counterEntry))
		return true
	})
	sort.Slice(entries, func(i, j int) bool {
		return labelsKey(entries[i].labels) < labelsKey(entries[j].labels)
	})
	return entries
}

func (r *Registry) renderGaugeVecs(b *strings.Builder) {
	var names []string
	r.gaugeVecs.Range(func(key, _ any) bool {
		names = append(names, key.(string))
		return true
	})
	sort.Strings(names)
	for _, name := range names {
		raw, _ := r.gaugeVecs.Load(name)
		gv := raw.(*GaugeVec)
		fmt.Fprintf(b, "# HELP %s %s\n", name, gv.help)
		fmt.Fprintf(b, "# TYPE %s gauge\n", name)
		for _, e := range gv.sortedEntries() {
			lbl := formatLabels(e.labels)
			if lbl == "" {
				fmt.Fprintf(b, "%s %d\n", name, e.value.Load())
			} else {
				fmt.Fprintf(b, "%s{%s} %d\n", name, lbl, e.value.Load())
			}
		}
	}
}

// CounterVec is a counter with label dimensions.
type CounterVec struct {
	help   string
	values sync.Map // labelsKey → *counterEntry
}

type counterEntry struct {
	labels map[string]string
	value  atomic.Int64
}

func (cv *CounterVec) sortedEntries() []*counterEntry {
	var entries []*counterEntry
	cv.values.Range(func(_, val any) bool {
		entries = append(entries, val.(*counterEntry))
		return true
	})
	sort.Slice(entries, func(i, j int) bool {
		return labelsKey(entries[i].labels) < labelsKey(entries[j].labels)
	})
	return entries
}

// Histogram tracks value distributions in buckets.
type Histogram struct {
	help    string
	buckets []float64 // upper bounds
	mu      sync.Mutex
	entries map[string]*histogramEntry
}

type histogramEntry struct {
	labels  map[string]string
	buckets []atomic.Int64 // count per bucket
	count   atomic.Int64
	sum     atomic.Int64 // microseconds for precision
}

// Default latency buckets (ms).
var defaultBuckets = []float64{5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000}

func newHistogram(help string) *Histogram {
	return &Histogram{
		help:    help,
		buckets: defaultBuckets,
		entries: make(map[string]*histogramEntry),
	}
}

func (h *Histogram) observe(labels map[string]string, value float64) {
	key := labelsKey(labels)

	h.mu.Lock()
	entry, ok := h.entries[key]
	if !ok {
		entry = &histogramEntry{
			labels:  labels,
			buckets: make([]atomic.Int64, len(h.buckets)),
		}
		h.entries[key] = entry
	}
	h.mu.Unlock()

	entry.count.Add(1)
	entry.sum.Add(int64(value * 1000)) // store as microseconds

	// Increment only the first matching bucket; rendering does cumulative.
	for i, bound := range h.buckets {
		if value <= bound {
			entry.buckets[i].Add(1)
			break
		}
	}
}

func (h *Histogram) render(b *strings.Builder, name string) {
	fmt.Fprintf(b, "# HELP %s %s\n", name, h.help)
	fmt.Fprintf(b, "# TYPE %s histogram\n", name)

	h.mu.Lock()
	// Sort entries for deterministic output.
	keys := make([]string, 0, len(h.entries))
	for k := range h.entries {
		keys = append(keys, k)
	}
	sort.Strings(keys)

	entries := make([]*histogramEntry, len(keys))
	for i, k := range keys {
		entries[i] = h.entries[k]
	}
	h.mu.Unlock()

	for _, entry := range entries {
		lbl := formatLabels(entry.labels)
		var cumulative int64
		for i, bound := range h.buckets {
			cumulative += entry.buckets[i].Load()
			if lbl == "" {
				fmt.Fprintf(b, "%s_bucket{le=\"%.0f\"} %d\n", name, bound, cumulative)
			} else {
				fmt.Fprintf(b, "%s_bucket{%s,le=\"%.0f\"} %d\n", name, lbl, bound, cumulative)
			}
		}
		count := entry.count.Load()
		sumMs := float64(entry.sum.Load()) / 1000.0
		if lbl == "" {
			fmt.Fprintf(b, "%s_bucket{le=\"+Inf\"} %d\n", name, count)
			fmt.Fprintf(b, "%s_sum %.3f\n", name, sumMs)
			fmt.Fprintf(b, "%s_count %d\n", name, count)
		} else {
			fmt.Fprintf(b, "%s_bucket{%s,le=\"+Inf\"} %d\n", name, lbl, count)
			fmt.Fprintf(b, "%s_sum{%s} %.3f\n", name, lbl, sumMs)
			fmt.Fprintf(b, "%s_count{%s} %d\n", name, lbl, count)
		}
	}
}

// labelsKey produces a deterministic string key from label pairs: the
// labels as formatLabels writes them, so two different label sets never share
// a key (an escaped value cannot hold the quote that ends it, whatever commas
// or equals signs it holds).
func labelsKey(labels map[string]string) string {
	return formatLabels(labels)
}

// formatLabels formats labels for Prometheus output (key="value").
func formatLabels(labels map[string]string) string {
	if len(labels) == 0 {
		return ""
	}
	keys := make([]string, 0, len(labels))
	for k := range labels {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var b strings.Builder
	for i, k := range keys {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(k)
		b.WriteString(`="`)
		b.WriteString(escapeLabelValue(labels[k]))
		b.WriteByte('"')
	}
	return b.String()
}

// labelValueEscaper escapes a label value as the Prometheus text exposition
// format defines: backslash, double quote and line feed. A label value can be
// a name the caller chose or the upstream echoed (the model), so unescaped it
// could end its label set and start a series of its own.
var labelValueEscaper = strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)

// escapeLabelValue returns v escaped for a label value; a value with nothing
// to escape is returned as it is.
func escapeLabelValue(v string) string {
	if !strings.ContainsAny(v, "\\\"\n") {
		return v
	}
	return labelValueEscaper.Replace(v)
}
