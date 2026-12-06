package resilience

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"strings"
	"time"
)

// socks5Dialer connects through a SOCKS5 proxy without the x/net dependency.
// Venues such as MEXC answer 403 to the datacenter IP under load, so the
// scanner needs the same egress route the Python executor already uses.
type socks5Dialer struct {
	proxyAddr string
	timeout   time.Duration
}

func newSOCKS5Dialer(proxyAddr string, timeout time.Duration) *socks5Dialer {
	if timeout <= 0 {
		timeout = 10 * time.Second
	}
	return &socks5Dialer{proxyAddr: proxyAddr, timeout: timeout}
}

// proxyAddrFromEnv reads an exchange-specific proxy setting such as
// MEXC_HTTP_PROXY, falling back to the generic SOCKS5_PROXY.
func proxyAddrFromEnv(exchange string) string {
	names := []string{"SOCKS5_PROXY"}
	if ex := strings.ToUpper(strings.TrimSpace(exchange)); ex != "" {
		names = append([]string{ex + "_HTTP_PROXY"}, names...)
	}
	for _, name := range names {
		raw := strings.TrimSpace(os.Getenv(name))
		if raw == "" {
			continue
		}
		addr := strings.TrimPrefix(strings.TrimPrefix(raw, "socks5h://"), "socks5://")
		if addr != "" {
			return addr
		}
	}
	return ""
}

func (d *socks5Dialer) DialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	if network != "tcp" && network != "tcp4" && network != "tcp6" {
		return nil, fmt.Errorf("socks5: unsupported network %q", network)
	}
	host, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, err
	}
	port, err := strconv.Atoi(portStr)
	if err != nil || port <= 0 || port > 65535 {
		return nil, errors.New("socks5: invalid destination port")
	}

	dialer := &net.Dialer{Timeout: d.timeout}
	conn, err := dialer.DialContext(ctx, "tcp", d.proxyAddr)
	if err != nil {
		return nil, err
	}
	if deadline, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(deadline)
	} else {
		_ = conn.SetDeadline(time.Now().Add(d.timeout))
	}

	if err := d.handshake(conn, host, port); err != nil {
		conn.Close()
		return nil, err
	}
	_ = conn.SetDeadline(time.Time{})
	return conn, nil
}

func (d *socks5Dialer) handshake(conn net.Conn, host string, port int) error {
	// Greeting: version 5, one method, no authentication.
	if _, err := conn.Write([]byte{0x05, 0x01, 0x00}); err != nil {
		return err
	}
	reply := make([]byte, 2)
	if _, err := io.ReadFull(conn, reply); err != nil {
		return err
	}
	if reply[0] != 0x05 {
		return errors.New("socks5: proxy returned an unsupported version")
	}
	if reply[1] != 0x00 {
		return errors.New("socks5: proxy requires authentication")
	}

	request := []byte{0x05, 0x01, 0x00}
	if ip := net.ParseIP(host); ip != nil {
		if ip4 := ip.To4(); ip4 != nil {
			request = append(request, 0x01)
			request = append(request, ip4...)
		} else {
			request = append(request, 0x04)
			request = append(request, ip.To16()...)
		}
	} else {
		if len(host) > 255 {
			return errors.New("socks5: destination host name too long")
		}
		request = append(request, 0x03, byte(len(host)))
		request = append(request, host...)
	}
	request = binary.BigEndian.AppendUint16(request, uint16(port))
	if _, err := conn.Write(request); err != nil {
		return err
	}

	header := make([]byte, 4)
	if _, err := io.ReadFull(conn, header); err != nil {
		return err
	}
	if header[0] != 0x05 {
		return errors.New("socks5: malformed proxy reply")
	}
	if header[1] != 0x00 {
		return fmt.Errorf("socks5: proxy refused the connection (code %d)", header[1])
	}

	var skip int
	switch header[3] {
	case 0x01:
		skip = 4
	case 0x04:
		skip = 16
	case 0x03:
		length := make([]byte, 1)
		if _, err := io.ReadFull(conn, length); err != nil {
			return err
		}
		skip = int(length[0])
	default:
		return errors.New("socks5: unsupported address type in proxy reply")
	}
	if _, err := io.ReadFull(conn, make([]byte, skip+2)); err != nil {
		return err
	}
	return nil
}
