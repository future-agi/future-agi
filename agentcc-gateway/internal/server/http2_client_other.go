//go:build !linux

package server

import "net"

func takeLittleAhead(*net.TCPConn, int) bool { return false }
