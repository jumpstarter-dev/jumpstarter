/*
Copyright 2026 The Jumpstarter Authors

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

package qemussh

import (
	"encoding/json"
	"fmt"
)

const (
	// AnnotationHost is the annotation key on Exporter CRs that
	// records which remote host an instance was assigned to.
	AnnotationHost = "qemu-ssh.jumpstarter.dev/host"

	// AnnotationCredentialsSecret records the SSH credentials Secret
	// name alongside the host assigned during Deploy.
	AnnotationCredentialsSecret = "qemu-ssh.jumpstarter.dev/credentials-secret"

	// AnnotationDeployedAt records when deployment completed (RFC3339). Its
	// presence is the deployment marker — DeployedAt returns deployed=true
	// when the annotation exists. The host annotation alone is set before
	// containers are created (so Cleanup can find them) and does not count.
	// The exporterset reconciler measures the never-registered startup
	// deadline from it, so a deploy that takes longer than the deadline to
	// succeed is not recycled the moment it finishes.
	AnnotationDeployedAt = "qemu-ssh.jumpstarter.dev/deployed-at"

	// defaultSSHUser is used when no user is specified.
	defaultSSHUser = "root"

	// defaultSSHPort is used when no port is specified.
	defaultSSHPort = 22

	// TransportSSH reaches the host over SSH (the default).
	TransportSSH = "ssh"

	// TransportAgent reaches a host agent that dialed out to the controller
	// (JEP-0021). host.name is then the name of a HostAgent in the
	// ExporterSet's namespace.
	TransportAgent = "agent"
)

// HostConfig describes the single remote lab host for an ExporterSet
// using the qemu-ssh provisioner. Each ExporterSet manages one host;
// additional hosts are modeled as additional ExporterSets under the
// same VirtualTargetClass. Capacity is controlled via ExporterSet
// replica bounds, not per-host slot accounting.
type HostConfig struct {
	// Transport is how the provisioner reaches the host: "ssh" (default) or
	// "agent".
	Transport string `json:"transport,omitempty"`

	// Name is the FQDN or IP of the remote host for "ssh", or the name of a
	// HostAgent in the ExporterSet's namespace for "agent".
	Name string `json:"name"`

	// Port is the SSH port (default: 22).
	Port int `json:"port,omitempty"`

	// User is the SSH username (default: "root").
	User string `json:"user,omitempty"`
}

// ParseHost extracts the host config from merged parameters and
// applies defaults. The expected YAML structure is:
//
//	parameters:
//	  host:
//	    name: lab-host-01.example.com
//	    user: root       # optional, default "root"
//	    port: 22         # optional, default 22
//
// or, for a host agent:
//
//	parameters:
//	  host:
//	    transport: agent
//	    name: mac-lab-07  # a HostAgent in the ExporterSet's namespace
//
// User and port are defaulted only for "ssh"; "agent" ignores them.
func ParseHost(mergedParameters map[string]any) (HostConfig, error) {
	hostRaw, ok := mergedParameters["host"]
	if !ok {
		return HostConfig{}, fmt.Errorf("parameters.host is required for qemu-ssh provisioner")
	}

	data, err := json.Marshal(hostRaw)
	if err != nil {
		return HostConfig{}, fmt.Errorf("marshal host: %w", err)
	}

	var host HostConfig
	if err := json.Unmarshal(data, &host); err != nil {
		return HostConfig{}, fmt.Errorf("unmarshal host: %w", err)
	}

	if host.Name == "" {
		return HostConfig{}, fmt.Errorf("parameters.host.name is required")
	}

	switch host.Transport {
	case "", TransportSSH:
		host.Transport = TransportSSH
	case TransportAgent:
		return host, nil
	default:
		return HostConfig{}, fmt.Errorf("parameters.host.transport must be %q or %q, got %q",
			TransportSSH, TransportAgent, host.Transport)
	}

	if host.User == "" {
		host.User = defaultSSHUser
	}
	if host.Port == 0 {
		host.Port = defaultSSHPort
	}

	return host, nil
}

// RuntimeConfig holds runtime-specific settings parsed from merged
// parameters.
type RuntimeConfig struct {
	KVM          bool
	ExtraDevices []string
	HostNetwork  bool
}

// ParseRuntimeConfig extracts runtime-specific settings from merged
// parameters (e.g. KVM enablement, extra devices, host networking).
func ParseRuntimeConfig(mergedParameters map[string]any) RuntimeConfig {
	runtimeRaw, ok := mergedParameters["runtime"]
	if !ok {
		return RuntimeConfig{}
	}

	runtimeMap, ok := runtimeRaw.(map[string]any)
	if !ok {
		return RuntimeConfig{}
	}

	var cfg RuntimeConfig

	if v, ok := runtimeMap["kvm"].(bool); ok {
		cfg.KVM = v
	}

	if v, ok := runtimeMap["host_network"].(bool); ok {
		cfg.HostNetwork = v
	}

	if devs, ok := runtimeMap["devices"].([]any); ok {
		for _, d := range devs {
			if s, ok := d.(string); ok {
				cfg.ExtraDevices = append(cfg.ExtraDevices, s)
			}
		}
	}

	return cfg
}
