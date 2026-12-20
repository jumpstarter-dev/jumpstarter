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
	"context"
	"crypto/tls"
	"crypto/x509"
	"net"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/keepalive"
)

// silenceableProxy terminates TCP like a passthrough Route's HAProxy: once
// silenced, it drops bytes both ways but keeps the controller's side open.
type silenceableProxy struct {
	addr           string
	silent         atomic.Bool
	upstreamClosed chan struct{}
}

func startSilenceableProxy(t *testing.T, upstream string) *silenceableProxy {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	p := &silenceableProxy{addr: ln.Addr().String(), upstreamClosed: make(chan struct{})}
	go func() {
		down, err := ln.Accept()
		if err != nil {
			return
		}
		defer func() { _ = down.Close() }()
		up, err := net.Dial("tcp", upstream)
		if err != nil {
			return
		}
		defer func() { _ = up.Close() }()
		go p.pipe(up, down)
		p.pipe(down, up)
		close(p.upstreamClosed)
	}()
	return p
}

func (p *silenceableProxy) pipe(dst, src net.Conn) {
	buf := make([]byte, 32<<10)
	for {
		n, err := src.Read(buf)
		if err != nil {
			return
		}
		if p.silent.Load() {
			continue
		}
		if _, err := dst.Write(buf[:n]); err != nil {
			return
		}
	}
}

// An exporter that vanishes without closing its socket (power loss, a
// partition) behind a TCP-terminating proxy leaves the proxy holding the
// controller's side open. Only the controller's HTTP/2 PINGs can notice.
func TestControllerClosesConnectionOfSilentPeerBehindProxy(t *testing.T) {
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

	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	svc := &ControllerService{ServerOptions: []grpc.ServerOption{
		// grpc-go raises a ping interval below 1s to 1s.
		grpc.KeepaliveParams(keepalive.ServerParameters{Time: time.Second, Timeout: time.Second}),
	}}
	ctx, cancel := context.WithCancel(t.Context())
	served := make(chan struct{})
	go func() {
		defer close(served)
		_ = svc.serve(ctx, listener, cert)
	}()
	t.Cleanup(func() {
		cancel()
		_ = listener.Close()
		<-served
	})

	proxy := startSilenceableProxy(t, listener.Addr().String())
	conn, err := grpc.NewClient(proxy.addr, grpc.WithTransportCredentials(
		credentials.NewTLS(&tls.Config{RootCAs: roots, ServerName: "localhost"})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })

	stream, err := healthpb.NewHealthClient(conn).Watch(t.Context(), &healthpb.HealthCheckRequest{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); err != nil {
		t.Fatalf("stream did not open through the proxy: %v", err)
	}

	proxy.silent.Store(true)

	select {
	case <-proxy.upstreamClosed:
	case <-time.After(10 * time.Second):
		t.Fatal("controller kept a silent peer's connection open for 10s with a 1s+1s keepalive")
	}
}
