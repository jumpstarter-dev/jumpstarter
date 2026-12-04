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

	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/qemudriver"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
)

const (
	qemuDriverType = "jumpstarter_driver_qemu.driver.Qemu"
	tcpDriverType  = "jumpstarter_driver_network.driver.TcpNetwork"
)

// enrichOptions are what differs between deployment flavours.
type enrichOptions struct {
	// launcherSocket is where QEMU is launched through jumpstarter-exec;
	// empty means the driver launches QEMU itself.
	launcherSocket string
	// sshPort is the host port the guest's SSH is forwarded to: a number,
	// or a placeholder resolved per instance.
	sshPort any
	// linuxFirmware defaults default_partitions to Linux firmware paths.
	linuxFirmware bool
}

// quadletEnrich matches the quadlet container layout: QEMU runs in the
// runtime container behind the launcher socket, and each instance has its
// own network namespace, so a fixed port is fine.
var quadletEnrich = enrichOptions{
	launcherSocket: launcherSocketPath,
	sshPort:        2222,
	linuxFirmware:  true,
}

// enrichExporterExport adjusts driver configuration for off-cluster
// deployment. The logic mirrors the in-cluster QEMU provisioner but
// paths match the quadlet container layout. It also aliases
// power/storage/serial as root refs for hardware-style client access
// when parameters.exposeRootDrivers is true (the default).
func enrichExporterExport(
	drivers []virtualtargetv1alpha1.DriverConfig,
	mergedParameters map[string]any,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	return enrichExporterExportWith(drivers, mergedParameters, quadletEnrich)
}

func enrichExporterExportWith(
	drivers []virtualtargetv1alpha1.DriverConfig,
	mergedParameters map[string]any,
	opts enrichOptions,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	if err := qemudriver.ValidateNoOwnedChildren(drivers); err != nil {
		return nil, err
	}

	result := make([]virtualtargetv1alpha1.DriverConfig, 0, len(drivers)+len(qemudriver.PresetRootChildren)+1)
	hasTCP := false

	for _, d := range drivers {
		if d.Type == tcpDriverType {
			hasTCP = true
		}

		if d.Type == qemuDriverType {
			var err error
			d, err = enrichQemuDriver(d, mergedParameters, opts)
			if err != nil {
				return nil, err
			}
		}
		result = append(result, d)
	}

	result = qemudriver.AliasPresetRoots(result, mergedParameters)

	if !hasTCP {
		result = append(result, virtualtargetv1alpha1.DriverConfig{
			Name: "tcp",
			Type: tcpDriverType,
			Config: mustJSON(map[string]any{
				"host": "127.0.0.1",
				"port": opts.sshPort,
			}),
		})
	}

	return result, nil
}

func enrichQemuDriver(
	d virtualtargetv1alpha1.DriverConfig,
	params map[string]any,
	opts enrichOptions,
) (virtualtargetv1alpha1.DriverConfig, error) {
	config := make(map[string]any)
	if d.Config != nil && d.Config.Raw != nil {
		if err := json.Unmarshal(d.Config.Raw, &config); err != nil {
			return d, fmt.Errorf("unmarshal QEMU driver config: %w", err)
		}
	}

	if opts.launcherSocket != "" {
		config["launcher_socket"] = opts.launcherSocket
	}

	setDefault(config, "arch", params, "arch")
	setDefault(config, "smp", params, "resources.cpu")
	setDefault(config, "mem", params, "resources.memory")
	setDefault(config, "disk_size", params, "storage.size")

	if _, hasPartitions := config["default_partitions"]; !hasPartitions && opts.linuxFirmware {
		arch, _ := config["arch"].(string)
		config["default_partitions"] = defaultPartitionsForArch(arch)
	}

	hostfwd, _ := config["hostfwd"].(map[string]any)
	if hostfwd == nil {
		hostfwd = make(map[string]any)
	}
	if _, hasSSH := hostfwd["ssh"]; !hasSSH {
		hostfwd["ssh"] = map[string]any{
			"hostaddr":  "127.0.0.1",
			"hostport":  opts.sshPort,
			"guestport": 22,
		}
		config["hostfwd"] = hostfwd
	}

	raw, _ := json.Marshal(config)
	d.Config = &apiextensionsv1.JSON{Raw: raw}
	return d, nil
}

func defaultPartitionsForArch(arch string) map[string]string {
	switch arch {
	case "aarch64":
		return map[string]string{
			"OVMF_CODE.fd": "/usr/share/AAVMF/AAVMF_CODE.fd",
			"OVMF_VARS.fd": "/usr/share/AAVMF/AAVMF_VARS.fd",
		}
	default:
		return map[string]string{
			"OVMF_CODE.fd": "/usr/share/edk2/ovmf/OVMF_CODE.fd",
			"OVMF_VARS.fd": "/usr/share/edk2/ovmf/OVMF_VARS.fd",
		}
	}
}

func setDefault(config map[string]any, key string, params map[string]any, paramPath string) {
	if _, exists := config[key]; exists {
		return
	}

	parts := splitDot(paramPath)
	var val any = params
	for _, p := range parts {
		m, ok := val.(map[string]any)
		if !ok {
			return
		}
		val = m[p]
	}

	if val != nil {
		if key == "disk_size" || key == "mem" {
			val = normalizeQemuSize(val)
		}
		config[key] = val
	}
}

func normalizeQemuSize(v any) any {
	s, ok := v.(string)
	if !ok || len(s) < 2 {
		return v
	}
	if s[len(s)-1] != 'i' {
		return v
	}
	switch s[len(s)-2] {
	case 'K', 'M', 'G', 'T', 'k', 'm', 'g', 't':
		return s[:len(s)-1]
	default:
		return v
	}
}

func splitDot(s string) []string {
	result := make([]string, 0, 2)
	start := 0
	for i := range s {
		if s[i] == '.' {
			result = append(result, s[start:i])
			start = i + 1
		}
	}
	result = append(result, s[start:])
	return result
}

func mustJSON(v any) *apiextensionsv1.JSON {
	raw, _ := json.Marshal(v)
	return &apiextensionsv1.JSON{Raw: raw}
}
