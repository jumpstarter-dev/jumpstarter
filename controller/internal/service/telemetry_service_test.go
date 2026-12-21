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
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/config"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"
)

// testSigner returns a deterministic Signer built from a fixed seed for use in tests.
func testSigner(t *testing.T) *oidc.Signer {
	t.Helper()
	signer, err := oidc.NewSignerFromSeed([]byte("test-seed"), "https://localhost:8085", "jumpstarter")
	if err != nil {
		t.Fatalf("failed to create test signer: %v", err)
	}
	return signer
}

// authedCtx returns a context containing a telemetry token for subject.
func authedCtx(t *testing.T, signer *oidc.Signer, subject string) context.Context {
	t.Helper()
	return metadata.NewIncomingContext(
		context.Background(),
		metadata.Pairs("authorization", "Bearer "+mustToken(t, signer, subject)),
	)
}

// telemetrySvcWithConfig builds a ControllerService whose authentication
// always fails with the same error that authFailureServiceCtx uses, but with
// an optional TelemetryConfig preset.  Since GetServiceEndpoints authenticates
// first, these tests verify the auth gate and the config-reading code path.
func telemetrySvcWithConfig(t *testing.T, cfg *config.Telemetry) (*ControllerService, context.Context) {
	t.Helper()
	_, ctx, _ := authFailureServiceCtx(t, "127.0.0.1:9999")
	svc := &ControllerService{
		Authn:           &failingAuthenticator{err: fmt.Errorf("token verification failed")},
		Authz:           noopAuthorizer{},
		Attr:            noopAttributesGetter{},
		TelemetryConfig: cfg,
	}
	return svc, ctx
}

func TestGetServiceEndpoints_RequiresAuthentication(t *testing.T) {
	svc, ctx := telemetrySvcWithConfig(t, &config.Telemetry{
		Enabled:  true,
		Endpoint: "telemetry:9093",
	})

	_, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if err == nil {
		t.Fatal("expected GetServiceEndpoints to fail without valid token")
	}
	if !strings.Contains(err.Error(), "token verification failed") {
		t.Errorf("expected 'token verification failed' in error, got: %v", err)
	}
}

func TestGetServiceEndpoints_NilConfig_ReturnsEmptyList(t *testing.T) {
	svc, ctx := authSuccessServiceCtx(t, nil)

	resp, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(resp.TelemetryEndpoints) != 0 {
		t.Errorf("expected empty telemetry_endpoints, got %d", len(resp.TelemetryEndpoints))
	}
}

func TestGetServiceEndpoints_DisabledConfig_ReturnsEmptyList(t *testing.T) {
	svc, ctx := authSuccessServiceCtx(t, &config.Telemetry{Enabled: false, Endpoint: "telemetry:9093"})

	resp, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(resp.TelemetryEndpoints) != 0 {
		t.Errorf("expected empty telemetry_endpoints when disabled, got %d", len(resp.TelemetryEndpoints))
	}
}

func TestGetServiceEndpoints_WithEndpoint_ReturnsEndpoint(t *testing.T) {
	svc, _ := authSuccessServiceCtx(t, &config.Telemetry{
		Enabled:     true,
		Endpoint:    "telemetry.jumpstarter.svc:9093",
		Certificate: "--- PEM ---",
		Logging: config.TelemetryLogging{
			Filter: config.TelemetryLoggingFilter{MinSeverity: "warning"},
		},
	})
	svc.Signer = testSigner(t)

	resp, err := svc.GetServiceEndpoints(externalCredential(t, nil), &pb.GetServiceEndpointsRequest{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if len(resp.TelemetryEndpoints) != 1 {
		t.Fatalf("expected 1 telemetry endpoint, got %d", len(resp.TelemetryEndpoints))
	}
	ep := resp.TelemetryEndpoints[0]
	if ep.Endpoint != "telemetry.jumpstarter.svc:9093" {
		t.Errorf("Endpoint = %q, want %q", ep.Endpoint, "telemetry.jumpstarter.svc:9093")
	}
	if ep.Certificate != "--- PEM ---" {
		t.Errorf("Certificate = %q, want %q", ep.Certificate, "--- PEM ---")
	}
	if ep.MinSeverity != "warning" {
		t.Errorf("MinSeverity = %q, want %q", ep.MinSeverity, "warning")
	}
}

func TestGetServiceEndpoints_DefaultsMinSeverityToInfo(t *testing.T) {
	svc, _ := authSuccessServiceCtx(t, &config.Telemetry{
		Enabled:  true,
		Endpoint: "telemetry:9093",
	})
	svc.Signer = testSigner(t)

	resp, err := svc.GetServiceEndpoints(externalCredential(t, nil), &pb.GetServiceEndpointsRequest{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if len(resp.TelemetryEndpoints) != 1 {
		t.Fatalf("expected 1 endpoint, got %d", len(resp.TelemetryEndpoints))
	}
	if resp.TelemetryEndpoints[0].MinSeverity != "info" {
		t.Errorf("MinSeverity = %q, want %q (default)", resp.TelemetryEndpoints[0].MinSeverity, "info")
	}
}

// externalCredential returns a context carrying a bearer token that the
// controller did not sign, as an external OIDC issuer would issue it.
func externalCredential(t *testing.T, expiresAt *jwt.NumericDate) context.Context {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	token, err := jwt.NewWithClaims(jwt.SigningMethodES256, jwt.RegisteredClaims{
		Issuer:    "https://dex.example.com",
		Subject:   "dex-user",
		Audience:  []string{"jumpstarter-cli"},
		ExpiresAt: expiresAt,
	}).SignedString(key)
	if err != nil {
		t.Fatal(err)
	}
	return metadata.NewIncomingContext(context.Background(), metadata.Pairs("authorization", "Bearer "+token))
}

// Telemetry cannot map an external credential to an Exporter or Client, so
// the controller issues a token naming the identity it authenticated.
func TestGetServiceEndpoints_TelemetryTokenNamesExternalCaller(t *testing.T) {
	now := time.Now()
	shortExpiry := jwt.NewNumericDate(now.Add(10 * time.Minute))
	cfg := &config.Telemetry{Enabled: true, Endpoint: "telemetry:9093"}
	tests := []struct {
		name             string
		service          func(*testing.T, *config.Telemetry) (*ControllerService, context.Context)
		credentialExpiry *jwt.NumericDate
		wantKind         string
		wantName         string
		// zero: the lifetime bound applies.
		wantExpiry time.Time
	}{
		{"exporter credential expires first", authSuccessServiceCtx, shortExpiry, "exporter", "test-exporter", shortExpiry.Time},
		{"client credential outlives the bound", authSuccessClientServiceCtx, jwt.NewNumericDate(now.Add(3 * time.Hour)), "client", "test-client", time.Time{}},
		{"credential without expiry", authSuccessServiceCtx, nil, "exporter", "test-exporter", time.Time{}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			svc, _ := tt.service(t, cfg)
			svc.Signer = testSigner(t)

			resp, err := svc.GetServiceEndpoints(externalCredential(t, tt.credentialExpiry), &pb.GetServiceEndpointsRequest{})
			if err != nil {
				t.Fatalf("GetServiceEndpoints: %v", err)
			}
			ep := resp.TelemetryEndpoints[0]
			if ep.Token == "" {
				t.Fatal("no telemetry token issued")
			}
			gotExpiry := ep.TokenExpiry.AsTime()
			if tt.wantExpiry.IsZero() {
				bound := time.Now().Add(telemetryTokenLifetime)
				if gotExpiry.After(bound) || gotExpiry.Before(bound.Add(-5*time.Second)) {
					t.Errorf("token_expiry = %v, want about %v", gotExpiry, bound)
				}
			} else if !gotExpiry.Equal(tt.wantExpiry) {
				t.Errorf("token_expiry = %v, want the credential expiry %v", gotExpiry, tt.wantExpiry)
			}
			tokenExpiry, err := svc.Signer.TokenExpiry(ep.Token)
			if err != nil || !tokenExpiry.Equal(gotExpiry) {
				t.Errorf("token exp = %v (%v), want token_expiry %v", tokenExpiry, err, gotExpiry)
			}

			telemetry := &TelemetryService{Signer: testSigner(t)}
			ctx := metadata.NewIncomingContext(context.Background(), metadata.Pairs("authorization", "Bearer "+ep.Token))
			id, err := telemetry.authenticatePushLogs(ctx)
			if err != nil {
				t.Fatalf("PushLogs authentication: %v", err)
			}
			if id.kind != tt.wantKind || id.namespace != "default" || id.name != tt.wantName {
				t.Errorf("PushLogs identity = %+v, want %s default/%s", id, tt.wantKind, tt.wantName)
			}
			if tt.wantKind == "exporter" {
				exporter, err := telemetry.authenticateExporter(ctx)
				if err != nil || exporter.key() != "default/"+tt.wantName {
					t.Errorf("MetricsStream identity = %+v (%v), want default/%s", exporter, err, tt.wantName)
				}
			}
		})
	}
}

func TestGetServiceEndpoints_EnabledNoEndpoint_FailedPrecondition(t *testing.T) {
	// This test exercises the empty-endpoint guard in the real GetServiceEndpoints
	// handler — after authentication succeeds. Previously all GetServiceEndpoints
	// tests used a failing authenticator, so this branch was never reached.
	svc, ctx := authSuccessServiceCtx(t, &config.Telemetry{Enabled: true, Endpoint: ""})

	_, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if err == nil {
		t.Fatal("expected error when telemetry enabled but endpoint is empty, got nil")
	}
	if status.Code(err) != codes.FailedPrecondition {
		t.Errorf("expected codes.FailedPrecondition, got %v", status.Code(err))
	}
}

// An empty response tells callers telemetry is disabled, so they stop renewing.
func TestGetServiceEndpoints_TokenIssuanceFailure_ReturnsError(t *testing.T) {
	svc, ctx := authSuccessServiceCtx(t, &config.Telemetry{Enabled: true, Endpoint: "telemetry:9093"})
	svc.Signer = nil

	resp, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if status.Code(err) != codes.Internal {
		t.Fatalf("expected codes.Internal, got %v (response %v)", err, resp)
	}
}

// writeTLSPEMFiles generates a self-signed cert, marshals it to PEM, and writes
// cert and key to temporary files.  Returns (certPath, keyPath).
func writeTLSPEMFiles(t *testing.T) (certPath, keyPath string) {
	t.Helper()

	tlsCert, err := NewSelfSignedCertificate("test", []string{"localhost"}, nil)
	if err != nil {
		t.Fatalf("NewSelfSignedCertificate: %v", err)
	}

	certPEM := pem.EncodeToMemory(&pem.Block{
		Type:  "CERTIFICATE",
		Bytes: tlsCert.Certificate[0],
	})

	keyDER, err := x509.MarshalPKCS8PrivateKey(tlsCert.PrivateKey)
	if err != nil {
		t.Fatalf("MarshalPKCS8PrivateKey: %v", err)
	}
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER})

	dir := t.TempDir()
	certPath = dir + "/tls.crt"
	keyPath = dir + "/tls.key"
	if err := os.WriteFile(certPath, certPEM, 0o600); err != nil {
		t.Fatalf("write cert: %v", err)
	}
	if err := os.WriteFile(keyPath, keyPEM, 0o600); err != nil {
		t.Fatalf("write key: %v", err)
	}
	return certPath, keyPath
}

func TestTelemetryService_LoadTLSCredentials_SelfSigned(t *testing.T) {
	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", "")

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	creds, selfSignedPEM, err := svc.loadTLSCredentials()
	if err != nil {
		t.Fatalf("loadTLSCredentials() with self-signed cert failed: %v", err)
	}
	if creds == nil {
		t.Fatal("expected non-nil credentials")
	}
	if selfSignedPEM == "" {
		t.Error("expected non-empty selfSignedPEM when no external cert is configured")
	}
	// Must be parseable PEM.
	block, _ := pem.Decode([]byte(selfSignedPEM))
	if block == nil {
		t.Errorf("selfSignedPEM is not valid PEM: %s", selfSignedPEM)
	}
}

func TestTelemetryService_LoadTLSCredentials_SelfSignedUsesAdvertisedEndpointForSAN(t *testing.T) {
	// The self-signed cert SAN must match the advertised endpoint hostname so
	// that TLS hostname verification succeeds when exporters connect.
	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", "")
	t.Setenv("GRPC_TELEMETRY_ENDPOINT", "telemetry.jumpstarter.svc:9093")

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, selfSignedPEM, err := svc.loadTLSCredentials()
	if err != nil {
		t.Fatalf("loadTLSCredentials() failed: %v", err)
	}
	if selfSignedPEM == "" {
		t.Fatal("expected non-empty selfSignedPEM")
	}

	block, _ := pem.Decode([]byte(selfSignedPEM))
	if block == nil {
		t.Fatal("selfSignedPEM is not valid PEM")
	}
	leaf, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		t.Fatalf("ParseCertificate: %v", err)
	}
	if len(leaf.DNSNames) != 1 || leaf.DNSNames[0] != "telemetry.jumpstarter.svc" {
		t.Errorf("expected SAN [telemetry.jumpstarter.svc], got %v", leaf.DNSNames)
	}
}

func TestTelemetryService_LoadTLSCredentials_SelfSignedFallsBackToLocalhostWhenNoEndpoint(t *testing.T) {
	// When GRPC_TELEMETRY_ENDPOINT is unset, the self-signed cert SAN defaults to "localhost".
	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", "")
	t.Setenv("GRPC_TELEMETRY_ENDPOINT", "")

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, selfSignedPEM, err := svc.loadTLSCredentials()
	if err != nil {
		t.Fatalf("loadTLSCredentials() failed: %v", err)
	}

	block, _ := pem.Decode([]byte(selfSignedPEM))
	if block == nil {
		t.Fatal("selfSignedPEM is not valid PEM")
	}
	leaf, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		t.Fatalf("ParseCertificate: %v", err)
	}
	if len(leaf.DNSNames) != 1 || leaf.DNSNames[0] != "localhost" {
		t.Errorf("expected SAN [localhost], got %v", leaf.DNSNames)
	}
}

func TestTelemetryService_LoadTLSCredentials_OnlyCertEnvVarReturnsError(t *testing.T) {
	certPath, _ := writeTLSPEMFiles(t)
	// Only cert set, key missing — must fail to avoid hiding a broken Secret mount.
	t.Setenv("EXTERNAL_CERT_PEM", certPath)
	t.Setenv("EXTERNAL_KEY_PEM", "")

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err := svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error when only EXTERNAL_CERT_PEM is set")
	}
	if !strings.Contains(err.Error(), "EXTERNAL_CERT_PEM and EXTERNAL_KEY_PEM must be set together") {
		t.Errorf("unexpected error message: %v", err)
	}
}

func TestTelemetryService_LoadTLSCredentials_OnlyKeyEnvVarReturnsError(t *testing.T) {
	_, keyPath := writeTLSPEMFiles(t)
	// Only key set, cert missing — must fail.
	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", keyPath)

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err := svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error when only EXTERNAL_KEY_PEM is set")
	}
	if !strings.Contains(err.Error(), "EXTERNAL_CERT_PEM and EXTERNAL_KEY_PEM must be set together") {
		t.Errorf("unexpected error message: %v", err)
	}
}

func TestTelemetryService_LoadTLSCredentials_WithValidPEMFiles(t *testing.T) {
	certPath, keyPath := writeTLSPEMFiles(t)
	t.Setenv("EXTERNAL_CERT_PEM", certPath)
	t.Setenv("EXTERNAL_KEY_PEM", keyPath)

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	creds, selfSignedPEM, err := svc.loadTLSCredentials()
	if err != nil {
		t.Fatalf("loadTLSCredentials() with valid PEM files failed: %v", err)
	}
	if creds == nil {
		t.Fatal("expected non-nil credentials")
	}
	// External cert provided — selfSignedPEM must be empty.
	if selfSignedPEM != "" {
		t.Errorf("expected empty selfSignedPEM when external cert is provided, got non-empty")
	}
}

func TestTelemetryService_LoadTLSCredentials_BadCertFileReturnsError(t *testing.T) {
	certFile, err := os.CreateTemp(t.TempDir(), "tls-*.crt")
	if err != nil {
		t.Fatalf("CreateTemp: %v", err)
	}
	if err := certFile.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}
	_, keyPath := writeTLSPEMFiles(t)

	t.Setenv("EXTERNAL_CERT_PEM", certFile.Name())
	t.Setenv("EXTERNAL_KEY_PEM", keyPath)

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err = svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error parsing empty cert file")
	}
	// Must be a parse error, not a file-not-found.
	if strings.Contains(err.Error(), "no such file") {
		t.Errorf("expected parse error, got: %v", err)
	}
}

func TestTelemetryService_LoadTLSCredentials_MissingCertFileReturnsError(t *testing.T) {
	_, keyPath := writeTLSPEMFiles(t)
	t.Setenv("EXTERNAL_CERT_PEM", "/does/not/exist/tls.crt")
	t.Setenv("EXTERNAL_KEY_PEM", keyPath)

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err := svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error reading missing cert file")
	}
}

func TestTelemetryService_LoadTLSCredentials_MissingKeyFileReturnsError(t *testing.T) {
	certPath, _ := writeTLSPEMFiles(t)
	t.Setenv("EXTERNAL_CERT_PEM", certPath)
	t.Setenv("EXTERNAL_KEY_PEM", "/does/not/exist/tls.key")

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err := svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error reading missing key file")
	}
	if !strings.Contains(err.Error(), "key") {
		t.Errorf("expected 'key' in error message, got: %v", err)
	}
}

func TestTelemetryService_LoadTLSCredentials_ValidCertInvalidKeyReturnsError(t *testing.T) {
	certPath, _ := writeTLSPEMFiles(t)

	keyFile, err := os.CreateTemp(t.TempDir(), "tls-*.key")
	if err != nil {
		t.Fatalf("CreateTemp: %v", err)
	}
	if err := keyFile.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	t.Setenv("EXTERNAL_CERT_PEM", certPath)
	t.Setenv("EXTERNAL_KEY_PEM", keyFile.Name())

	svc := &TelemetryService{BindAddr: ":9093", Signer: testSigner(t)}
	_, _, err = svc.loadTLSCredentials()
	if err == nil {
		t.Fatal("expected error parsing mismatched cert/key pair")
	}
}

func TestTelemetryService_Start_FailsWhenExternalCertFileMissing(t *testing.T) {
	t.Setenv("EXTERNAL_CERT_PEM", "/no/such/cert.pem")
	t.Setenv("EXTERNAL_KEY_PEM", "/no/such/key.pem")

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	svc := &TelemetryService{BindAddr: ":0", Signer: testSigner(t)}
	err := svc.Start(ctx)
	if err == nil {
		t.Fatal("expected Start to fail with missing cert files")
	}
	if !strings.Contains(err.Error(), "TLS") {
		t.Errorf("expected 'TLS' in error, got: %v", err)
	}
}

// startTelemetryGRPCServer starts a TelemetryService on a random local port and
// returns the listen address, a log buffer capturing structured output, and a cleanup func.
func startTelemetryGRPCServer(t *testing.T, signer *oidc.Signer) (addr string, logBuf *bytes.Buffer, cleanup func()) {
	t.Helper()

	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr = lis.Addr().String()
	if err := lis.Close(); err != nil {
		t.Fatalf("close listener: %v", err)
	}

	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", "")
	t.Setenv("GRPC_TELEMETRY_ENDPOINT", addr)

	logBuf = &bytes.Buffer{}
	svc := &TelemetryService{BindAddr: addr, Signer: signer, LogOutput: logBuf}
	ctx, cancel := context.WithCancel(context.Background())

	errCh := make(chan error, 1)
	go func() {
		errCh <- svc.Start(ctx)
	}()

	deadline := time.Now().Add(5 * time.Second)
	var client pb.TelemetryServiceClient
	var conn *grpc.ClientConn
	tlsCreds := credentials.NewTLS(&tls.Config{InsecureSkipVerify: true}) //nolint:gosec // test-only self-signed cert
	for time.Now().Before(deadline) {
		conn, err = grpc.NewClient(addr, grpc.WithTransportCredentials(tlsCreds))
		if err != nil {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		client = pb.NewTelemetryServiceClient(conn)
		probeCtx := metadata.NewOutgoingContext(
			context.Background(),
			metadata.Pairs("authorization", "Bearer "+mustToken(t, signer, "exporter:jumpstarter:probe:1")),
		)
		_, err = client.PushLogs(probeCtx, &pb.PushLogsRequest{})
		if err == nil || status.Code(err) != codes.Unavailable {
			break
		}
		_ = conn.Close()
		conn = nil
		time.Sleep(10 * time.Millisecond)
	}
	if conn == nil {
		cancel()
		t.Fatalf("telemetry gRPC server did not become ready: Start returned %v", <-errCh)
	}

	cleanup = func() {
		_ = conn.Close()
		cancel()
		t.Logf("telemetry server stopped: %v", <-errCh)
	}
	_ = client // returned via dialTelemetryClient helper below
	return addr, logBuf, cleanup
}

func TestTelemetryService_StartDrainsLokiAfterGRPCStops(t *testing.T) {
	signer := testSigner(t)

	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr := lis.Addr().String()
	if err := lis.Close(); err != nil {
		t.Fatalf("close listener: %v", err)
	}

	t.Setenv("EXTERNAL_CERT_PEM", "")
	t.Setenv("EXTERNAL_KEY_PEM", "")
	t.Setenv("GRPC_TELEMETRY_ENDPOINT", addr)

	var (
		mu           sync.Mutex
		pushRejected bool
		bodyHasEntry bool
		probe        func() error
		releaseOnce  sync.Once
	)
	release := make(chan struct{})
	releaseFlush := func() { releaseOnce.Do(func() { close(release) }) }
	entered := make(chan struct{})
	var enteredOnce sync.Once

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		rejected := false
		if probe != nil {
			rejected = probe() != nil
		}
		mu.Lock()
		if rejected {
			pushRejected = true
		}
		if bytes.Contains(body, []byte("drain-me")) {
			bodyHasEntry = true
		}
		mu.Unlock()
		enteredOnce.Do(func() { close(entered) })
		<-release
		w.WriteHeader(http.StatusNoContent)
	}))
	// Last registered cleanup runs first. Release the handler before Close,
	// which waits for that handler to return.
	t.Cleanup(srv.Close)
	t.Cleanup(releaseFlush)

	pusher, err := NewLokiPusher(LokiConfig{URL: srv.URL, QueueDepth: 10}, nil)
	if err != nil {
		t.Fatal(err)
	}
	// Keep the entry queued until the shutdown flush. A tick during gRPC
	// stop would post it while PushLogs is still accepted.
	pusher.flushInterval = time.Hour

	svc := &TelemetryService{
		BindAddr:        addr,
		MetricsBindAddr: "0",
		Signer:          signer,
		Loki:            pusher,
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	errCh := make(chan error, 1)
	go func() {
		errCh <- svc.Start(ctx)
	}()

	deadline := time.Now().Add(5 * time.Second)
	var conn *grpc.ClientConn
	tlsCreds := credentials.NewTLS(&tls.Config{InsecureSkipVerify: true}) //nolint:gosec // test-only self-signed cert
	token := mustToken(t, signer, "exporter:jumpstarter:drain:1")
	for time.Now().Before(deadline) {
		conn, err = grpc.NewClient(addr, grpc.WithTransportCredentials(tlsCreds))
		if err != nil {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		client := pb.NewTelemetryServiceClient(conn)
		probeCtx := metadata.NewOutgoingContext(
			context.Background(),
			metadata.Pairs("authorization", "Bearer "+token),
		)
		probe = func() error {
			_, err := client.PushLogs(probeCtx, &pb.PushLogsRequest{})
			return err
		}
		_, err = client.PushLogs(probeCtx, &pb.PushLogsRequest{})
		if err == nil || status.Code(err) != codes.Unavailable {
			break
		}
		_ = conn.Close()
		conn = nil
		time.Sleep(10 * time.Millisecond)
	}
	if conn == nil {
		cancel()
		releaseFlush()
		t.Fatalf("telemetry gRPC server did not become ready: Start returned %v", <-errCh)
	}
	t.Cleanup(func() { _ = conn.Close() })

	svc.Loki.Enqueue(logEntry("drain-me"))
	cancel()

	select {
	case <-entered:
	case err := <-errCh:
		t.Fatalf("Start returned before the Loki flush: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for the shutdown Loki flush")
	}

	select {
	case err := <-errCh:
		t.Fatalf("Start returned while the Loki flush was still in flight: %v", err)
	case <-time.After(200 * time.Millisecond):
	}

	releaseFlush()

	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Start did not return after the Loki flush")
	}

	mu.Lock()
	defer mu.Unlock()
	if !bodyHasEntry {
		t.Fatal("shutdown flush did not include the queued log entry")
	}
	if !pushRejected {
		t.Fatal("shutdown flush ran while gRPC was still accepting PushLogs")
	}
}

// mustToken returns a telemetry token for subject, as GetServiceEndpoints issues it.
func mustToken(t *testing.T, signer *oidc.Signer, subject string) string {
	t.Helper()
	token, err := signer.WithAudience(oidc.TelemetryAudience).Token(subject)
	if err != nil {
		t.Fatalf("sign token: %v", err)
	}
	return token
}

func dialTelemetryClient(t *testing.T, addr string) (pb.TelemetryServiceClient, func()) {
	t.Helper()
	tlsCreds := credentials.NewTLS(&tls.Config{InsecureSkipVerify: true}) //nolint:gosec // test-only self-signed cert
	conn, err := grpc.NewClient(addr, grpc.WithTransportCredentials(tlsCreds))
	if err != nil {
		t.Fatalf("grpc.NewClient: %v", err)
	}
	return pb.NewTelemetryServiceClient(conn), func() { _ = conn.Close() }
}

func TestTelemetryService_PushLogs_OverGRPC(t *testing.T) {
	signer := testSigner(t)
	addr, logBuf, cleanup := startTelemetryGRPCServer(t, signer)
	defer cleanup()

	client, closeConn := dialTelemetryClient(t, addr)
	defer closeConn()

	token := mustToken(t, signer, "exporter:jumpstarter:test-exporter:abc123")
	ctx := metadata.NewOutgoingContext(
		context.Background(),
		metadata.Pairs("authorization", "Bearer "+token),
	)

	resp, err := client.PushLogs(ctx, &pb.PushLogsRequest{
		Entries: []*pb.LogEntry{
			{Severity: "info", Message: "grpc integration hello", Component: "exporter", Exporter: "test-exporter"},
		},
	})
	if err != nil {
		t.Fatalf("PushLogs over gRPC: %v", err)
	}
	if resp.GetAccepted() != 1 {
		t.Errorf("Accepted = %d, want 1", resp.GetAccepted())
	}
	if resp.GetDropped() != 0 {
		t.Errorf("Dropped = %d, want 0", resp.GetDropped())
	}

	logged := logBuf.String()
	if !strings.Contains(logged, "grpc integration hello") {
		t.Errorf("expected log message in output, got:\n%s", logged)
	}
	if !strings.Contains(logged, `"exporter":"test-exporter"`) {
		t.Errorf("expected exporter label in output, got:\n%s", logged)
	}
}

func TestTelemetryService_PushLogs_OverGRPC_RejectsMissingToken(t *testing.T) {
	signer := testSigner(t)
	addr, _, cleanup := startTelemetryGRPCServer(t, signer)
	defer cleanup()

	client, closeConn := dialTelemetryClient(t, addr)
	defer closeConn()

	_, err := client.PushLogs(context.Background(), &pb.PushLogsRequest{
		Entries: []*pb.LogEntry{{Severity: "info", Message: "unauthenticated"}},
	})
	if err == nil {
		t.Fatal("expected error without authorization metadata")
	}
	if status.Code(err) != codes.Unauthenticated {
		t.Errorf("expected Unauthenticated, got %v", status.Code(err))
	}
}

func TestTelemetryService_PushLogs_OverGRPC_RejectsInvalidToken(t *testing.T) {
	signer := testSigner(t)
	addr, _, cleanup := startTelemetryGRPCServer(t, signer)
	defer cleanup()

	client, closeConn := dialTelemetryClient(t, addr)
	defer closeConn()

	ctx := metadata.NewOutgoingContext(
		context.Background(),
		metadata.Pairs("authorization", "Bearer not-a-real-token"),
	)
	_, err := client.PushLogs(ctx, &pb.PushLogsRequest{
		Entries: []*pb.LogEntry{{Severity: "info", Message: "bad token"}},
	})
	if err == nil {
		t.Fatal("expected error with invalid token")
	}
	if status.Code(err) != codes.Unauthenticated {
		t.Errorf("expected Unauthenticated, got %v", status.Code(err))
	}
}

func TestTelemetryService_PushLogs_OverGRPC_BatchLimit(t *testing.T) {
	signer := testSigner(t)
	addr, _, cleanup := startTelemetryGRPCServer(t, signer)
	defer cleanup()

	client, closeConn := dialTelemetryClient(t, addr)
	defer closeConn()

	token := mustToken(t, signer, "exporter:jumpstarter:test-exporter:abc123")
	ctx := metadata.NewOutgoingContext(
		context.Background(),
		metadata.Pairs("authorization", "Bearer "+token),
	)

	entries := make([]*pb.LogEntry, 600)
	for i := range entries {
		entries[i] = &pb.LogEntry{
			Severity:  "info",
			Message:   fmt.Sprintf("batch entry %d", i),
			Exporter:  "test-exporter",
			Component: "exporter",
		}
	}

	resp, err := client.PushLogs(ctx, &pb.PushLogsRequest{Entries: entries})
	if err != nil {
		t.Fatalf("PushLogs over gRPC: %v", err)
	}
	if resp.GetAccepted() != 500 {
		t.Errorf("Accepted = %d, want 500", resp.GetAccepted())
	}
	if resp.GetDropped() != 100 {
		t.Errorf("Dropped = %d, want 100", resp.GetDropped())
	}
}

func TestTelemetryService_PushLogs_RequiresAuthentication(t *testing.T) {
	svc := &TelemetryService{BindAddr: ":0", Signer: testSigner(t), LogOutput: io.Discard}

	_, err := svc.PushLogs(context.Background(), &pb.PushLogsRequest{})
	if err == nil {
		t.Fatal("expected PushLogs to fail without a token")
	}
	if !strings.Contains(err.Error(), "missing") {
		t.Errorf("expected 'missing' in error, got: %v", err)
	}
}

func TestTelemetryService_PushLogs_RejectsInvalidToken(t *testing.T) {
	svc := &TelemetryService{BindAddr: ":0", Signer: testSigner(t), LogOutput: io.Discard}
	ctx := metadata.NewIncomingContext(
		context.Background(),
		metadata.Pairs("authorization", "Bearer not-a-real-token"),
	)

	_, err := svc.PushLogs(ctx, &pb.PushLogsRequest{})
	if err == nil {
		t.Fatal("expected PushLogs to fail with an invalid token")
	}
	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected a gRPC status, got %v", err)
	}
	if st.Message() != "invalid token" {
		t.Fatalf("client message = %q, want %q (must not wrap jwt parse error)", st.Message(), "invalid token")
	}
}

func TestTelemetryService_PushLogs_ReturnsAcceptedCount(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:test-exporter:abc123")

	entries := []*pb.LogEntry{
		{Severity: "info", Message: "hello", Component: "exporter", Exporter: "test-exporter"},
		{Severity: "warning", Message: "slow", Component: "exporter"},
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: entries})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 2 {
		t.Errorf("Accepted = %d, want 2", resp.Accepted)
	}
	if resp.Dropped != 0 {
		t.Errorf("Dropped = %d, want 0", resp.Dropped)
	}
}

func TestTelemetryService_PushLogs_EmptyBatch_ReturnsZero(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:test-exporter:abc123")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 0 {
		t.Errorf("Accepted = %d, want 0 for empty batch", resp.Accepted)
	}
}

func TestTelemetryService_PushLogs_AllFieldsLogged(t *testing.T) {
	var out bytes.Buffer
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: &out}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:lab-exporter:abc123")

	entry := &pb.LogEntry{
		Timestamp:  timestamppb.New(time.Date(2026, 12, 21, 10, 0, 0, 5, time.UTC)),
		Severity:   "error",
		Message:    "flash failed in <module> && a -> b",
		Component:  "exporter",
		Exporter:   "lab-exporter",
		Lease:      "lease-42",
		Client:     "ci-client",
		Operation:  "flash",
		Result:     "failure",
		DriverType: "storage",
		ExtraFields: map[string]string{
			"build_id": "nightly-99",
			"pipeline": "ci-main",
		},
	}

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{entry}})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	want := `{"build_id":"nightly-99","client":"ci-client","component":"exporter","driver_type":"storage",` +
		`"exporter":"lab-exporter","lease_id":"lease-42","msg":"flash failed in <module> && a -> b",` +
		`"namespace":"jumpstarter","operation":"flash","pipeline":"ci-main","result":"failure",` +
		`"severity":"error","ts":"2026-12-21T10:00:00.000000005Z"}` + "\n"
	if out.String() != want {
		t.Errorf("line = %s, want %s", out.String(), want)
	}
}

func TestTelemetryService_PushLogs_LokiDoesNotAlsoLogIngestedEntries(t *testing.T) {
	var logBuf bytes.Buffer

	signer := testSigner(t)
	pusher := &LokiPusher{queueDepth: 10, now: time.Now}
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, Loki: pusher, LogOutput: &logBuf}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:lab-exporter:abc123")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{{
		Severity: "error",
		Message:  "flash failed",
		Exporter: "lab-exporter",
	}}})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Fatalf("Accepted = %d, want 1", resp.Accepted)
	}
	if strings.Contains(logBuf.String(), "flash failed") {
		t.Fatalf("ingested event was also written to LogOutput:\n%s", logBuf.String())
	}

	pusher.mu.Lock()
	defer pusher.mu.Unlock()
	if len(pusher.entries) != 1 {
		t.Fatalf("queued entries = %d, want 1", len(pusher.entries))
	}
	if pusher.entries[0].GetMessage() != "flash failed" {
		t.Fatalf("queued message = %q", pusher.entries[0].GetMessage())
	}
}

func TestTelemetryService_PushLogs_WritesEveryEntryAsOneJSONLine(t *testing.T) {
	// More identical entries than zap's sampler passes in a second, at the
	// level where the service logger would also attach a stack trace.
	var out bytes.Buffer
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: &out}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:lab-exporter:abc123")

	entries := make([]*pb.LogEntry, 300)
	for i := range entries {
		entries[i] = &pb.LogEntry{Severity: "error", Message: "flash failed", Timestamp: timestamppb.Now()}
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: entries})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Accepted != 300 {
		t.Fatalf("Accepted = %d, want 300", resp.Accepted)
	}
	lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n")
	if len(lines) != 300 {
		t.Fatalf("wrote %d lines for 300 accepted entries", len(lines))
	}
	wantKeys := []string{"exporter", "msg", "namespace", "severity", "ts"}
	for _, line := range lines {
		var got map[string]string
		if err := json.Unmarshal([]byte(line), &got); err != nil {
			t.Fatalf("line is not a JSON object of strings: %q: %v", line, err)
		}
		if keys := slices.Sorted(maps.Keys(got)); !slices.Equal(keys, wantKeys) {
			t.Fatalf("line keys = %v, want %v: %q", keys, wantKeys, line)
		}
		if got["msg"] != "flash failed" || got["severity"] != "error" || got["exporter"] != "lab-exporter" {
			t.Fatalf("line = %q", line)
		}
		if n := strings.Count(line, `"ts":`); n != 1 {
			t.Fatalf("line has %d ts keys: %q", n, line)
		}
	}
}

func TestTelemetryService_PushLogs_AcceptsClientToken(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "client:jumpstarter:ci-client:uid1")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{
		{Severity: "info", Message: "from jmp", Component: "cli"},
	}})
	if err != nil {
		t.Fatalf("PushLogs with client token: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
}

func TestTelemetryService_PushLogs_OverwritesClientFromToken(t *testing.T) {
	signer := testSigner(t)
	pusher, err := NewLokiPusher(LokiConfig{URL: "http://127.0.0.1:1", QueueDepth: 8}, testDroppedCounter())
	if err != nil {
		t.Fatal(err)
	}
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, Loki: pusher}
	ctx := authedCtx(t, signer, "client:jumpstarter:ci-client:uid1")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{{
		Severity:  "info",
		Message:   "from jmp",
		Component: "cli",
	}}})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Accepted != 1 {
		t.Fatalf("Accepted = %d, want 1", resp.Accepted)
	}
	queued := pusher.queued()
	if len(queued) != 1 {
		t.Fatalf("queued = %d, want 1", len(queued))
	}
	if queued[0].Client != "ci-client" {
		t.Errorf("client = %q, want token identity ci-client", queued[0].Client)
	}
	if queued[0].Namespace != "jumpstarter" {
		t.Errorf("namespace = %q, want jumpstarter", queued[0].Namespace)
	}
	if queued[0].Exporter != "" {
		t.Errorf("client PushLogs must not stamp exporter from the client name, got %q", queued[0].Exporter)
	}
}

func TestTelemetryService_PushLogs_DropsClientExporterClaim(t *testing.T) {
	signer := testSigner(t)
	pusher, err := NewLokiPusher(LokiConfig{URL: "http://127.0.0.1:1", QueueDepth: 8}, testDroppedCounter())
	if err != nil {
		t.Fatal(err)
	}
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, Loki: pusher}
	ctx := authedCtx(t, signer, "client:jumpstarter:ci-client:uid1")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{
		{Severity: "info", Message: "ok", Component: "cli"},
		{Severity: "info", Message: "spoofed", Component: "cli", Exporter: "spoofed"},
	}})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	if resp.Dropped != 1 {
		t.Errorf("Dropped = %d, want 1", resp.Dropped)
	}
	queued := pusher.queued()
	if len(queued) != 1 {
		t.Fatalf("queued = %d, want 1", len(queued))
	}
	if queued[0].Message != "ok" {
		t.Errorf("queued message = %q, want ok", queued[0].Message)
	}
	if queued[0].Exporter != "" {
		t.Errorf("exporter = %q, want empty", queued[0].Exporter)
	}
	if queued[0].Client != "ci-client" {
		t.Errorf("client = %q, want token identity ci-client", queued[0].Client)
	}
}

func TestTelemetryService_PushLogs_RejectsWrongClient(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "client:jumpstarter:ci-client:uid1")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{
		{Severity: "info", Message: "ok", Component: "cli", Client: "ci-client"},
		{Severity: "info", Message: "bad", Component: "cli", Client: "other-client"},
	}})
	if err != nil {
		t.Fatalf("expected mismatch entries to be dropped, not fail the RPC: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	if resp.Dropped != 1 {
		t.Errorf("Dropped = %d, want 1", resp.Dropped)
	}
}

func TestTelemetryService_PushLogs_RejectsEmptyNamespaceInToken(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	// Token with empty namespace: exporter::my-exporter:uid1
	ctx := authedCtx(t, signer, "exporter::my-exporter:uid1")

	_, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{
		{Severity: "info", Message: "test"},
	}})
	if err == nil {
		t.Fatal("expected PushLogs to reject token with empty namespace")
	}
	if !strings.Contains(err.Error(), "incomplete exporter identity") {
		t.Errorf("expected 'incomplete exporter identity' in error, got: %v", err)
	}
}

func TestTelemetryService_PushLogs_RejectsEmptyExporterNameInToken(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	// Token with empty exporter name: exporter:my-namespace::uid1
	ctx := authedCtx(t, signer, "exporter:my-namespace::uid1")

	_, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{
		{Severity: "info", Message: "test"},
	}})
	if err == nil {
		t.Fatal("expected PushLogs to reject token with empty exporter name")
	}
	if !strings.Contains(err.Error(), "incomplete exporter identity") {
		t.Errorf("expected 'incomplete exporter identity' in error, got: %v", err)
	}
}

func TestTelemetryService_PushLogs_RejectsWrongExporter(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:real-exporter:uid1")

	// One good entry + one with a mismatched exporter: good one accepted, bad one dropped.
	entries := []*pb.LogEntry{
		{Severity: "info", Message: "ok", Exporter: "real-exporter"},
		{Severity: "info", Message: "bad", Exporter: "other-exporter"},
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: entries})
	if err != nil {
		t.Fatalf("expected no error, got: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	if resp.Dropped != 1 {
		t.Errorf("Dropped = %d, want 1", resp.Dropped)
	}
}

func TestTelemetryService_PushLogs_RejectsWrongNamespace(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:my-exporter:uid1")

	entries := []*pb.LogEntry{
		{Severity: "info", Message: "ok", Exporter: "my-exporter", Namespace: "jumpstarter"},
		{Severity: "info", Message: "bad", Exporter: "my-exporter", Namespace: "other-ns"},
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: entries})
	if err != nil {
		t.Fatalf("expected no error, got: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	if resp.Dropped != 1 {
		t.Errorf("Dropped = %d, want 1", resp.Dropped)
	}
}

func TestTelemetryService_PushLogs_AcceptsMatchingNamespaceAndExporter(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:my-exporter:uid1")

	entry := &pb.LogEntry{
		Severity:  "info",
		Message:   "hello",
		Exporter:  "my-exporter",
		Namespace: "jumpstarter",
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{entry}})
	if err != nil {
		t.Fatalf("PushLogs returned unexpected error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
}

func TestTelemetryService_PushLogs_InjectsAuthenticatedIdentityWhenOmitted(t *testing.T) {
	// Exporter and namespace are required Loki stream labels.
	// When entries omit these fields, the server injects the authenticated
	// values from the token so that all log entries have proper identity context.

	var logBuf bytes.Buffer
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: &logBuf}
	ctx := authedCtx(t, signer, "exporter:my-namespace:my-exporter:uid1")

	// Entry with no exporter or namespace — should be accepted and the server
	// will inject the authenticated values (my-exporter, my-namespace) from the token.
	entry := &pb.LogEntry{
		Severity: "info",
		Message:  "entry without explicit identity",
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{entry}})
	if err != nil {
		t.Fatalf("PushLogs returned unexpected error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1 (entry should be accepted with injected identity)", resp.Accepted)
	}
	if resp.Dropped != 0 {
		t.Errorf("Dropped = %d, want 0", resp.Dropped)
	}

	// Verify the injected values appear in log output.
	logged := logBuf.String()
	if !strings.Contains(logged, `"exporter":"my-exporter"`) {
		t.Errorf("expected injected exporter 'my-exporter' in log output, got:\n%s", logged)
	}
	if !strings.Contains(logged, `"namespace":"my-namespace"`) {
		t.Errorf("expected injected namespace 'my-namespace' in log output, got:\n%s", logged)
	}
	if !strings.Contains(logged, `"ts":"`) {
		t.Errorf("expected the receive time as ts for an entry without one, got:\n%s", logged)
	}
}

func TestTelemetryService_PushLogs_ExtraFieldsCappedAt16(t *testing.T) {
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: io.Discard}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:test-exporter:uid1")

	// Send 20 extra_fields — server should accept the entry but only log up to 16.
	extra := make(map[string]string, 20)
	for i := range 20 {
		extra[fmt.Sprintf("key%02d", i)] = "v"
	}
	entry := &pb.LogEntry{
		Severity:    "info",
		Message:     "many fields",
		ExtraFields: extra,
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{entry}})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
}

func TestTelemetryService_PushLogs_StripsReservedExtraFieldKeys(t *testing.T) {
	var out bytes.Buffer
	signer := testSigner(t)
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, LogOutput: &out}
	ctx := authedCtx(t, signer, "exporter:jumpstarter:test-exporter:uid1")

	// Reserved keys must be stripped; non-reserved ones must pass through.
	entry := &pb.LogEntry{
		Timestamp: timestamppb.New(time.Date(2026, 12, 21, 10, 0, 0, 0, time.UTC)),
		Severity:  "info",
		Message:   "test",
		ExtraFields: map[string]string{
			"":           "injected",
			"exporter":   "injected",
			"component":  "injected",
			"lease_id":   "injected",
			"msg":        "injected",
			"severity":   "injected",
			"ts":         "injected",
			"custom_key": "allowed",
		},
	}
	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{entry}})
	if err != nil {
		t.Fatalf("PushLogs returned error: %v", err)
	}
	if resp.Accepted != 1 {
		t.Errorf("Accepted = %d, want 1", resp.Accepted)
	}
	want := `{"custom_key":"allowed","exporter":"test-exporter","msg":"test","namespace":"jumpstarter",` +
		`"severity":"info","ts":"2026-12-21T10:00:00Z"}` + "\n"
	if out.String() != want {
		t.Errorf("line = %s, want %s", out.String(), want)
	}
}

func TestTelemetryEndpoint(t *testing.T) {
	tests := []struct {
		name    string
		env     string
		want    string
		wantErr bool
	}{
		{"empty", "", "", false},
		{"valid host:port", "telemetry.svc:9093", "telemetry.svc:9093", false},
		{"valid IP:port", "10.0.0.1:9093", "10.0.0.1:9093", false},
		{"missing port", "telemetry.svc", "", true},
		{"just port", ":9093", "", true},
		{"garbage", "not a valid endpoint!", "", true},
		{"has scheme", "http://host:9093", "", true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Setenv("GRPC_TELEMETRY_ENDPOINT", tt.env)
			got, err := telemetryEndpoint()
			if tt.wantErr {
				if err == nil {
					t.Fatalf("telemetryEndpoint() expected error for %q, got %q", tt.env, got)
				}
				return
			}
			if err != nil {
				t.Fatalf("telemetryEndpoint() unexpected error: %v", err)
			}
			if got != tt.want {
				t.Errorf("telemetryEndpoint() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestEndpointToSAN(t *testing.T) {
	tests := []struct {
		name     string
		endpoint string
		wantDNS  []string
		wantIPs  int
		wantErr  bool
	}{
		{"valid hostname:port", "telemetry.svc:9093", []string{"telemetry.svc"}, 0, false},
		{"valid IP:port", "10.0.0.1:9093", nil, 1, false},
		{"port-only is rejected", ":9093", nil, 0, true},
		{"missing port", "telemetry.svc", nil, 0, true},
		{"empty string", "", nil, 0, true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			dns, ips, err := endpointToSAN(tt.endpoint)
			if tt.wantErr {
				if err == nil {
					t.Fatalf("expected error for %q, got dns=%v ips=%v", tt.endpoint, dns, ips)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if len(dns) != len(tt.wantDNS) {
				t.Errorf("dns = %v, want %v", dns, tt.wantDNS)
			}
			for i := range tt.wantDNS {
				if i < len(dns) && dns[i] != tt.wantDNS[i] {
					t.Errorf("dns[%d] = %q, want %q", i, dns[i], tt.wantDNS[i])
				}
			}
			if len(ips) != tt.wantIPs {
				t.Errorf("got %d IPs, want %d", len(ips), tt.wantIPs)
			}
		})
	}
}

func TestTelemetryService_truncate(t *testing.T) {
	cases := []struct {
		input string
		n     int
		want  string
	}{
		{"abcde", 10, "abcde"},
		{"abcde", 5, "abcde"},
		{"abcde", 3, "abc"},
		{"héllo", 5, "héll"}, // multi-byte: é=2 bytes, h(1)+é(2)+l(1)+l(1)=5 exact, o would exceed
		{"", 5, ""},
	}
	for _, tc := range cases {
		got := truncate(tc.input, tc.n)
		if got != tc.want {
			t.Errorf("truncate(%q, %d) = %q, want %q", tc.input, tc.n, got, tc.want)
		}
	}
}

func TestGetServiceEndpoints_AuthFailure_LogsWithPeer(t *testing.T) {
	svc, ctx, buf := authFailureServiceCtx(t, "10.0.0.5:5555")

	_, err := svc.GetServiceEndpoints(ctx, &pb.GetServiceEndpointsRequest{})
	if err == nil {
		t.Fatal("expected error, got nil")
	}

	logged := buf.String()
	if !strings.Contains(logged, "exporter authentication failed") {
		t.Errorf("expected 'exporter authentication failed' in log, got:\n%s", logged)
	}
	if !strings.Contains(logged, "10.0.0.5") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
}

func TestTelemetryService_PushLogs_LokiDoesNotAlsoLogClientEntries(t *testing.T) {
	var logBuf bytes.Buffer
	signer := testSigner(t)
	pusher := &LokiPusher{queueDepth: 10, now: time.Now}
	svc := &TelemetryService{BindAddr: ":0", Signer: signer, Loki: pusher, LogOutput: &logBuf}
	ctx := authedCtx(t, signer, "client:jumpstarter:ci-client:uid1")

	resp, err := svc.PushLogs(ctx, &pb.PushLogsRequest{Entries: []*pb.LogEntry{{
		Severity: "error",
		Message:  "flash failed",
	}}})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Accepted != 1 {
		t.Fatalf("Accepted = %d, want 1", resp.Accepted)
	}
	if strings.Contains(logBuf.String(), "flash failed") {
		t.Fatalf("ingested entry was also written to LogOutput:\n%s", logBuf.String())
	}
	queued := pusher.queued()
	if len(queued) != 1 || queued[0].Message != "flash failed" {
		t.Fatalf("queued = %#v, want the ingested entry", queued)
	}
}
