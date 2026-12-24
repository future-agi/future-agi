package cache

import (
	"log/slog"
	"math"
	"reflect"
	"runtime/debug"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	// entryOverhead is the memory an entry holds beside its reply and its
	// strings: the entry, its place in the order and its slot in the index.
	entryOverhead = 256

	// minDefaultMaxBytes is the default limit when the process has no Go memory
	// limit to take a share of, and the least that share may be.
	minDefaultMaxBytes = 64 << 20

	// suspectMaxBytes is where a configured limit is taken for a wrong unit: a
	// number meant as MiB stays below it up to 1 TiB, one meant as KiB up to 1 GiB.
	suspectMaxBytes = 1 << 20
)

// storeLimit is the byte limit of a memory store for its configured setting.
func storeLimit(setting string, configured int) int64 {
	if configured > 0 && configured < suspectMaxBytes {
		slog.Warn("the cache limit is in bytes and very small: replies larger than it are not stored",
			"setting", setting, "value", configured)
	}
	return resolveMaxBytes(configured, goMemoryLimit())
}

// resolveMaxBytes turns a max_size_bytes setting into a store's limit, where 0
// is no limit. Unset (0) is a quarter of the Go memory limit, which the gateway
// sets at start from its container's memory: a fixed default would be too much
// for a small gateway or too little for a large one. Negative is no limit.
func resolveMaxBytes(configured int, goMemLimit int64) int64 {
	switch {
	case configured > 0:
		return int64(configured)
	case configured < 0:
		return 0
	case goMemLimit == math.MaxInt64:
		return minDefaultMaxBytes
	default:
		return max(goMemLimit/4, minDefaultMaxBytes)
	}
}

// goMemoryLimit is the Go memory limit in force, math.MaxInt64 when there is none.
func goMemoryLimit() int64 { return debug.SetMemoryLimit(-1) }

// responseSize estimates the heap a stored reply holds. It reads lengths, never
// contents, so its cost does not grow with the length of the texts.
func responseSize(resp *models.ChatCompletionResponse) int64 {
	return heapSize(reflect.ValueOf(resp))
}

// heapSize is the memory v refers to, not v's own size. It walks the type, so a
// field added to a reply later is counted without a change here.
func heapSize(v reflect.Value) int64 {
	var n int64
	switch v.Kind() {
	case reflect.String:
		n = int64(v.Len())
	case reflect.Pointer:
		if !v.IsNil() {
			n = int64(v.Type().Elem().Size()) + heapSize(v.Elem())
		}
	case reflect.Slice:
		n = int64(v.Cap()) * int64(v.Type().Elem().Size())
		if v.Type().Elem().Kind() != reflect.Uint8 {
			for i := range v.Len() {
				n += heapSize(v.Index(i))
			}
		}
	case reflect.Struct:
		for i := range v.NumField() {
			n += heapSize(v.Field(i))
		}
	case reflect.Map:
		if v.IsNil() {
			break
		}
		// A map allocates at least 8 slots, and up to twice what it holds.
		slot := int64(v.Type().Key().Size() + v.Type().Elem().Size())
		n = slot * int64(max(8, 2*v.Len()))
		for it := v.MapRange(); it.Next(); {
			n += heapSize(it.Key()) + heapSize(it.Value())
		}
	}
	return n
}
