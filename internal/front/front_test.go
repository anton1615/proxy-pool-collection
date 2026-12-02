package front

import (
	"bytes"
	"io"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/anton1615/proxy-pool-collection/internal/eventlog"
)

func fakeSocks(t *testing.T) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				req := make([]byte, 10) // VER CMD RSV ATYP ipv4 port
				if _, err := io.ReadFull(c, req); err != nil {
					return
				}
				c.Write(SuccessReply)
				io.Copy(c, c)
			}(c)
		}
	}()
	return ln.Addr().String(), func() { ln.Close() }
}

func fakeHTTP(t *testing.T) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				var head bytes.Buffer
				b := make([]byte, 1)
				for {
					if _, err := c.Read(b); err != nil {
						return
					}
					head.WriteByte(b[0])
					if bytes.HasSuffix(head.Bytes(), []byte("\r\n\r\n")) {
						break
					}
				}
				c.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
				io.Copy(c, c)
			}(c)
		}
	}()
	return ln.Addr().String(), func() { ln.Close() }
}

func startFront(t *testing.T, target func() (Target, error)) (*Server, *eventlog.Log, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "events.jsonl")
	log, err := eventlog.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	s := &Server{Bind: "127.0.0.1", Log: log, Every: time.Millisecond}
	if err := s.Start(target); err != nil {
		t.Fatalf("start: %v", err)
	}
	return s, log, path
}

func TestSOCKS5RelayEcho(t *testing.T) {
	back, stop := fakeSocks(t)
	defer stop()
	s, _, _ := startFront(t, func() (Target, error) {
		return Target{Addr: back, UID: "u1", Backend: "b1"}, nil
	})
	defer s.Close()
	c, err := net.Dial("tcp", s.Addr())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.Write([]byte{5, 1, 0})
	greet := make([]byte, 2)
	if _, err := io.ReadFull(c, greet); err != nil || !bytes.Equal(greet, []byte{5, 0}) {
		t.Fatalf("greet=%v err=%v", greet, err)
	}
	c.Write([]byte{5, 1, 0, 1, 127, 0, 0, 1, 0, 80})
	reply := make([]byte, 10)
	if _, err := io.ReadFull(c, reply); err != nil {
		t.Fatalf("reply: %v", err)
	}
	if !bytes.Equal(reply, SuccessReply) {
		t.Fatalf("reply=%v", reply)
	}
	c.Write([]byte("PING"))
	got := make([]byte, 4)
	if _, err := io.ReadFull(c, got); err != nil || string(got) != "PING" {
		t.Fatalf("echo=%q err=%v", got, err)
	}
}

func TestHTTPConnectRelayEcho(t *testing.T) {
	back, stop := fakeHTTP(t)
	defer stop()
	s, _, _ := startFront(t, func() (Target, error) {
		return Target{Addr: back, UID: "u2", Backend: "b2"}, nil
	})
	defer s.Close()
	c, err := net.Dial("tcp", s.Addr())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.Write([]byte("CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"))
	resp := make([]byte, 39)
	if _, err := io.ReadFull(c, resp); err != nil {
		t.Fatalf("resp: %v", err)
	}
	if string(resp) != "HTTP/1.1 200 Connection Established\r\n\r\n" {
		t.Fatalf("resp=%q", resp)
	}
	c.Write([]byte("GET / HTTP/1.1\r\n\r\n"))
	buf := make([]byte, 18)
	if _, err := io.ReadFull(c, buf); err != nil || string(buf) != "GET / HTTP/1.1\r\n\r\n" {
		t.Fatalf("echo=%q err=%v", buf, err)
	}
}

func TestNotProxyGets405AndLabel(t *testing.T) {
	s, _, logPath := startFront(t, func() (Target, error) { return Target{Addr: "127.0.0.1:1"}, nil })
	defer s.Close()
	c, err := net.Dial("tcp", s.Addr())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.Write([]byte("hello\n"))
	buf := make([]byte, 12)
	io.ReadFull(c, buf)
	if !bytes.HasPrefix(buf, []byte("HTTP/1.1 405")) {
		t.Fatalf("resp=%q", buf)
	}
	s.Flush(Target{UID: "u", Backend: "b"})
	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(data, []byte("not_proxy")) {
		t.Fatalf("events=%s", data)
	}
}

func TestKillIdleClosesTunnel(t *testing.T) {
	back, stop := fakeSocks(t)
	defer stop()
	s, _, _ := startFront(t, func() (Target, error) { return Target{Addr: back, UID: "u3"}, nil })
	defer s.Close()
	c, err := net.Dial("tcp", s.Addr())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	c.Write([]byte{5, 1, 0})
	io.ReadFull(c, make([]byte, 2))
	c.Write([]byte{5, 1, 0, 1, 127, 0, 0, 1, 0, 80})
	io.ReadFull(c, make([]byte, 10))
	time.Sleep(5 * time.Millisecond)
	if n := s.KillIdle(time.Millisecond, time.Millisecond); n != 1 {
		t.Fatalf("killed=%d want 1", n)
	}
}
