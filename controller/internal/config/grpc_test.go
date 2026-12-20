package config

import (
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/keepalive"
)

func TestLoadGrpcConfigurationMinimalConfigReturnsSlice(t *testing.T) {
	cfg := Grpc{
		Keepalive: Keepalive{
			MinTime:             "5s",
			PermitWithoutStream: new(true),
		},
	}

	options, err := LoadGrpcConfiguration(cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if len(options) < 1 {
		t.Fatalf("expected at least 1 server option, got %d", len(options))
	}
}

func TestLoadGrpcConfigurationWithTimeoutAndIntervalTime(t *testing.T) {
	cfg := Grpc{
		Keepalive: Keepalive{
			MinTime:             "1s",
			PermitWithoutStream: new(true),
			Timeout:             "30s",
			IntervalTime:        "5s",
		},
	}

	options, err := LoadGrpcConfiguration(cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if len(options) != 2 {
		t.Fatalf("expected 2 server options (enforcement policy + server parameters), got %d", len(options))
	}
}

func TestLoadGrpcConfigurationInvalidTimeoutReturnsError(t *testing.T) {
	cfg := Grpc{
		Keepalive: Keepalive{
			MinTime: "1s",
			Timeout: "abc",
		},
	}

	_, err := LoadGrpcConfiguration(cfg)
	if err == nil {
		t.Fatal("expected error for invalid timeout, got nil")
	}

	if !strings.Contains(err.Error(), "timeout") {
		t.Fatalf("expected error mentioning 'timeout', got: %v", err)
	}
}

func TestLoadGrpcConfigurationInvalidIntervalTimeReturnsError(t *testing.T) {
	cfg := Grpc{
		Keepalive: Keepalive{
			MinTime:      "1s",
			IntervalTime: "xyz",
		},
	}

	_, err := LoadGrpcConfiguration(cfg)
	if err == nil {
		t.Fatal("expected error for invalid intervalTime, got nil")
	}

	if !strings.Contains(err.Error(), "intervalTime") {
		t.Fatalf("expected error mentioning 'intervalTime', got: %v", err)
	}
}

func TestLoadGrpcConfigurationWithConnectionLifetimeFields(t *testing.T) {
	cfg := Grpc{
		Keepalive: Keepalive{
			MinTime:               "1s",
			PermitWithoutStream:   new(true),
			MaxConnectionIdle:     "5m",
			MaxConnectionAge:      "30m",
			MaxConnectionAgeGrace: "10s",
		},
	}

	options, err := LoadGrpcConfiguration(cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if len(options) != 2 {
		t.Fatalf("expected 2 server options (enforcement policy + server parameters), got %d", len(options))
	}
}

func TestLoadGrpcConfigurationInvalidConnectionLifetimeFields(t *testing.T) {
	tests := []struct {
		name      string
		cfg       Grpc
		wantInErr string
	}{
		{
			name: "invalid maxConnectionIdle",
			cfg: Grpc{
				Keepalive: Keepalive{
					MinTime:           "1s",
					MaxConnectionIdle: "bad",
				},
			},
			wantInErr: "maxConnectionIdle",
		},
		{
			name: "invalid maxConnectionAge",
			cfg: Grpc{
				Keepalive: Keepalive{
					MinTime:          "1s",
					MaxConnectionAge: "bad",
				},
			},
			wantInErr: "maxConnectionAge",
		},
		{
			name: "invalid maxConnectionAgeGrace",
			cfg: Grpc{
				Keepalive: Keepalive{
					MinTime:               "1s",
					MaxConnectionAgeGrace: "bad",
				},
			},
			wantInErr: "maxConnectionAgeGrace",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := LoadGrpcConfiguration(tt.cfg)
			if err == nil {
				t.Fatalf("expected error for %s, got nil", tt.wantInErr)
			}
			if !strings.Contains(err.Error(), tt.wantInErr) {
				t.Fatalf("expected error mentioning %q, got: %v", tt.wantInErr, err)
			}
		})
	}
}

func TestKeepaliveSettingsDefaultToServerPings(t *testing.T) {
	policy, params, err := keepaliveSettings(Keepalive{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	wantPolicy := keepalive.EnforcementPolicy{MinTime: time.Second, PermitWithoutStream: true}
	if policy != wantPolicy {
		t.Errorf("policy = %+v, want %+v", policy, wantPolicy)
	}
	wantParams := keepalive.ServerParameters{Time: 10 * time.Second, Timeout: 180 * time.Second}
	if params != wantParams {
		t.Errorf("params = %+v, want %+v", params, wantParams)
	}
}

func TestKeepaliveSettingsKeepConfiguredValues(t *testing.T) {
	policy, params, err := keepaliveSettings(Keepalive{
		MinTime:               "5s",
		PermitWithoutStream:   new(false),
		Timeout:               "30s",
		IntervalTime:          "2m",
		MaxConnectionIdle:     "5m",
		MaxConnectionAge:      "30m",
		MaxConnectionAgeGrace: "10s",
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	wantPolicy := keepalive.EnforcementPolicy{MinTime: 5 * time.Second}
	if policy != wantPolicy {
		t.Errorf("policy = %+v, want %+v", policy, wantPolicy)
	}
	wantParams := keepalive.ServerParameters{
		Time:                  2 * time.Minute,
		Timeout:               30 * time.Second,
		MaxConnectionIdle:     5 * time.Minute,
		MaxConnectionAge:      30 * time.Minute,
		MaxConnectionAgeGrace: 10 * time.Second,
	}
	if params != wantParams {
		t.Errorf("params = %+v, want %+v", params, wantParams)
	}
}
