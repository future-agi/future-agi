package main

import (
	"os"
	"runtime/debug"
	"strconv"
	"strings"
)

const (
	autoMemLimitRatioNum = 4
	autoMemLimitRatioDen = 5 // 80% of available host/cgroup memory
	minAutoMemLimitBytes = 256 << 20
)

// computeAutoGOMEMLIMIT returns 80% of the container/host memory limit in bytes
// when GOMEMLIMIT is not explicitly set, or 0 if no reliable limit can be read.
func computeAutoGOMEMLIMIT(cgroupV2Path, cgroupV1Path, meminfoPath string) int64 {
	if strings.TrimSpace(os.Getenv("GOMEMLIMIT")) != "" {
		return 0
	}
	var limit int64
	if n, ok := readPositiveInt64File(cgroupV2Path); ok && n > 0 && n < (1<<60) {
		limit = n
	} else if n, ok := readPositiveInt64File(cgroupV1Path); ok && n > 0 && n < (1<<60) {
		limit = n
	}
	if memTotal := readMemTotalBytes(meminfoPath); memTotal > 0 {
		if limit == 0 || memTotal < limit {
			limit = memTotal
		}
	}
	if limit <= 0 {
		return 0
	}
	target := (limit * autoMemLimitRatioNum) / autoMemLimitRatioDen
	if target < minAutoMemLimitBytes {
		return 0
	}
	return target
}

func applyAutoGOMEMLIMIT() int64 {
	target := computeAutoGOMEMLIMIT(
		"/sys/fs/cgroup/memory.max",
		"/sys/fs/cgroup/memory/memory.limit_in_bytes",
		"/proc/meminfo",
	)
	if target > 0 {
		debug.SetMemoryLimit(target)
	}
	return target
}

func readPositiveInt64File(path string) (int64, bool) {
	if path == "" {
		return 0, false
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	raw := strings.TrimSpace(string(b))
	if raw == "" || raw == "max" {
		return 0, false
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || n <= 0 {
		return 0, false
	}
	return n, true
}

func readMemTotalBytes(path string) int64 {
	if path == "" {
		return 0
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return 0
	}
	for _, line := range strings.Split(string(b), "\n") {
		if !strings.HasPrefix(line, "MemTotal:") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 2 {
			return 0
		}
		kb, err := strconv.ParseInt(fields[1], 10, 64)
		if err != nil || kb <= 0 {
			return 0
		}
		return kb * 1024
	}
	return 0
}
