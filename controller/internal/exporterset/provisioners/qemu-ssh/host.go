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
	// AnnotationRemote is the single annotation Deploy writes about an
	// exporter's remote instance: the SSH connection and, once complete, its
	// deploy time, as a remoteRecord. Its presence marks that remote resources
	// may exist and must be cleaned up.
	AnnotationRemote = "qemu-ssh.jumpstarter.dev/remote"

	// defaultSSHUser is used when no user is specified.
	defaultSSHUser = "root"

	// defaultSSHPort is used when no port is specified.
	defaultSSHPort = 22
)

// ParseHost extracts the SSH endpoint from merged parameters and applies
// defaults. It returns a ConnectionConfig with Secret left empty for the caller
// to fill from the credentials Secret. Each ExporterSet manages one host; more
// hosts are more ExporterSets under the same VirtualTargetClass. The expected
// YAML structure is:
//
//	parameters:
//	  host:
//	    name: lab-host-01.example.com
//	    user: root       # optional, default "root"
//	    port: 22         # optional, default 22
func ParseHost(mergedParameters map[string]any) (ConnectionConfig, error) {
	hostRaw, ok := mergedParameters["host"]
	if !ok {
		return ConnectionConfig{}, fmt.Errorf("parameters.host is required for qemu-ssh provisioner")
	}

	data, err := json.Marshal(hostRaw)
	if err != nil {
		return ConnectionConfig{}, fmt.Errorf("marshal host: %w", err)
	}

	// Parameters name the host "name"; ConnectionConfig stores it as "host". Keep
	// that mapping here so the stored record stays independent of the schema.
	var params struct {
		Name string `json:"name"`
		Port int    `json:"port"`
		User string `json:"user"`
	}
	if err := json.Unmarshal(data, &params); err != nil {
		return ConnectionConfig{}, fmt.Errorf("unmarshal host: %w", err)
	}
	if params.Name == "" {
		return ConnectionConfig{}, fmt.Errorf("parameters.host.name is required")
	}

	conn := ConnectionConfig{Host: params.Name, Port: params.Port, User: params.User}
	if conn.User == "" {
		conn.User = defaultSSHUser
	}
	if conn.Port == 0 {
		conn.Port = defaultSSHPort
	}

	return conn, nil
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
