package resilience

import (
	"context"
	"io"
	"net"
	"os"
	"strings"
	"testing"
	"time"
)

func TestProxyAddrFromEnvPrefersExchangeSpecific(t *testing.T) {
	t.Setenv("SOCKS5_PROXY", "socks5://127.0.0.1:9999")
	t.Setenv("MEXC_HTTP_PROXY", "socks5h://127.0.0.1:40000")

	if got := proxyAddrFromEnv("mexc"); got != "127.0.0.1:40000" {
		t.Fatalf("exchange-specific proxy not preferred: %q", got)
	}
	if got := proxyAddrFromEnv("okx"); got != "127.0.0.1:9999" {
		t.Fatalf("generic fallback not used: %q", got)
	}

	os.Unsetenv("SOCKS5_PROXY")
	os.Unsetenv("MEXC_HTTP_PROXY")
	if got := proxyAddrFromEnv("mexc"); got != "" {
		t.Fatalf("expected no proxy when unset, got %q", got)
	}
}

func TestNewHTTPClientUsesProxyTransportOnlyWhenConfigured(t *testing.T) {
	t.Setenv("MEXC_HTTP_PROXY", "")
	t.Setenv("SOCKS5_PROXY", "")
	if c := newHTTPClient("mexc", time.Second); c.Transport != nil {
		t.Fatal("expected the default transport when no proxy is configured")
	}

	t.Setenv("MEXC_HTTP_PROXY", "socks5://127.0.0.1:40000")
	c := newHTTPClient("mexc", time.Second)
	if c.Transport == nil {
		t.Fatal("expected a proxy transport when a proxy is configured")
	}
}

// fakeSOCKS5Server performs the greeting handshake and echoes back the
// requested destination so the test can assert the dialer encodes it properly.
func fakeSOCKS5Server(t *testing.T, wantHost string, wantPort int) (net.Listener, chan string) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	seen := make(chan string, 1)
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		greeting := make([]byte, 3)
		if _, err := io.ReadFull(conn, greeting); err != nil {
			return
		}
		if _, err := conn.Write([]byte{0x05, 0x00}); err != nil {
			return
		}
		header := make([]byte, 4)
		if _, err := io.ReadFull(conn, header); err != nil {
			return
		}
		var host string
		switch header[3] {
		case 0x03:
			length := make([]byte, 1)
			if _, err := io.ReadFull(conn, length); err != nil {
				return
			}
			name := make([]byte, int(length[0]))
			if _, err := io.ReadFull(conn, name); err != nil {
				return
			}
			host = string(name)
		case 0x01:
			ip := make([]byte, 4)
			if _, err := io.ReadFull(conn, ip); err != nil {
				return
			}
			host = net.IP(ip).String()
		default:
			return
		}
		portBytes := make([]byte, 2)
		if _, err := io.ReadFull(conn, portBytes); err != nil {
			return
		}
		port := int(portBytes[0])<<8 | int(portBytes[1])
		seen <- host + ":" + itoa(port)
		// Success reply with a dummy bound address.
		_, _ = conn.Write([]byte{0x05, 0x00, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
	}()
	return listener, seen
}

func itoa(v int) string {
	if v == 0 {
		return "0"
	}
	var digits []byte
	for v > 0 {
		digits = append([]byte{byte('0' + v%10)}, digits...)
		v /= 10
	}
	return string(digits)
}

func TestSOCKS5DialerEncodesDestinationAndConnects(t *testing.T) {
	listener, seen := fakeSOCKS5Server(t, "contract.mexc.com", 443)
	defer listener.Close()

	dialer := newSOCKS5Dialer(listener.Addr().String(), 2*time.Second)
	conn, err := dialer.DialContext(context.Background(), "tcp", "contract.mexc.com:443")
	if err != nil {
		t.Fatalf("dial through fake socks5: %v", err)
	}
	defer conn.Close()

	select {
	case got := <-seen:
		if got != "contract.mexc.com:443" {
			t.Fatalf("proxy saw %q, want contract.mexc.com:443", got)
		}
	case <-time.After(time.Second):
		t.Fatal("fake proxy never received the connect request")
	}
}

func TestSOCKS5DialerRejectsAuthRequired(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		buf := make([]byte, 3)
		_, _ = io.ReadFull(conn, buf)
		_, _ = conn.Write([]byte{0x05, 0x02}) // username/password required
	}()

	dialer := newSOCKS5Dialer(listener.Addr().String(), time.Second)
	_, err = dialer.DialContext(context.Background(), "tcp", "example.com:443")
	if err == nil || !strings.Contains(err.Error(), "authentication") {
		t.Fatalf("expected an authentication error, got %v", err)
	}
}
