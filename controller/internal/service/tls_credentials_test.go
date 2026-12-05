/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package service

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net"
	"strings"
	"testing"
)

func TestServerTLSConfigRequiresTLS13(t *testing.T) {
	cert, err := NewSelfSignedCertificate("test", []string{"localhost"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(cert.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	roots := x509.NewCertPool()
	roots.AddCert(leaf)

	listener, err := tls.Listen("tcp", "127.0.0.1:0", serverTLSConfig(cert))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			_ = conn.(*tls.Conn).Handshake()
			_ = conn.Close()
		}
	}()

	dial := func(maxVersion uint16) (*tls.Conn, error) {
		return tls.Dial("tcp", listener.Addr().String(), &tls.Config{
			RootCAs:    roots,
			ServerName: "localhost",
			MaxVersion: maxVersion,
		})
	}

	t.Run("TLS 1.3 client connects", func(t *testing.T) {
		conn, err := dial(tls.VersionTLS13)
		if err != nil {
			t.Fatalf("TLS 1.3 handshake failed: %v", err)
		}
		defer func() { _ = conn.Close() }()
		if v := conn.ConnectionState().Version; v != tls.VersionTLS13 {
			t.Fatalf("negotiated %s, want TLS 1.3", tls.VersionName(v))
		}
	})

	t.Run("TLS 1.2 client is refused", func(t *testing.T) {
		conn, err := dial(tls.VersionTLS12)
		if err == nil {
			_ = conn.Close()
			t.Fatalf("TLS 1.2 handshake succeeded with %s", tls.VersionName(conn.ConnectionState().Version))
		}
		var opErr *net.OpError
		if !errors.As(err, &opErr) || !strings.Contains(err.Error(), "protocol version not supported") {
			t.Fatalf("want a protocol version alert from the server, got: %v", err)
		}
	})
}
