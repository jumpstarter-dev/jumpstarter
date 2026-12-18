package config

import (
	"cmp"
	"fmt"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/keepalive"
)

func LoadGrpcConfiguration(config Grpc) ([]grpc.ServerOption, error) {
	policy, params, err := keepaliveSettings(config.Keepalive)
	if err != nil {
		return nil, err
	}
	return []grpc.ServerOption{
		grpc.KeepaliveEnforcementPolicy(policy),
		grpc.KeepaliveParams(params),
	}, nil
}

// keepaliveSettings applies the defaults documented on Keepalive. The server
// pings by default so a peer that vanished behind a proxy is noticed.
func keepaliveSettings(ka Keepalive) (keepalive.EnforcementPolicy, keepalive.ServerParameters, error) {
	minTime, err := ParseDuration(ka.MinTime)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive minTime: %w", err)
	}

	timeout, err := ParseDuration(ka.Timeout)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive timeout: %w", err)
	}

	intervalTime, err := ParseDuration(ka.IntervalTime)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive intervalTime: %w", err)
	}

	maxConnectionIdle, err := ParseDuration(ka.MaxConnectionIdle)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive maxConnectionIdle: %w", err)
	}

	maxConnectionAge, err := ParseDuration(ka.MaxConnectionAge)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive maxConnectionAge: %w", err)
	}

	maxConnectionAgeGrace, err := ParseDuration(ka.MaxConnectionAgeGrace)
	if err != nil {
		return keepalive.EnforcementPolicy{}, keepalive.ServerParameters{}, fmt.Errorf("failed to parse keepalive maxConnectionAgeGrace: %w", err)
	}

	policy := keepalive.EnforcementPolicy{
		MinTime:             cmp.Or(minTime, time.Second),
		PermitWithoutStream: ka.PermitWithoutStream == nil || *ka.PermitWithoutStream,
	}
	params := keepalive.ServerParameters{
		Timeout:               cmp.Or(timeout, 180*time.Second),
		Time:                  cmp.Or(intervalTime, 10*time.Second),
		MaxConnectionIdle:     maxConnectionIdle,
		MaxConnectionAge:      maxConnectionAge,
		MaxConnectionAgeGrace: maxConnectionAgeGrace,
	}
	return policy, params, nil
}
