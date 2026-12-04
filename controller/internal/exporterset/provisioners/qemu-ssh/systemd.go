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
	"context"
	"fmt"
	"strings"

	"sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	// DeploymentSystemd runs each instance as a systemd user unit of the host
	// agent's account (see native.go), for Linux hosts. The unit file stays
	// in the instance directory under the agent's base directory and is
	// linked into the user manager with `systemctl --user link`, so the
	// agent never writes outside its base directory.
	//
	// The account needs a user manager that runs without a login session
	// (`loginctl enable-linger <user>`), and access to /dev/kvm for KVM.
	DeploymentSystemd = "systemd"

	// systemctlPath is absolute so an agent can allowlist exactly it.
	systemctlPath = "/usr/bin/systemctl"

	defaultSystemdPath = "/usr/local/bin:/usr/bin:/bin"
)

var systemdFlavour = nativeFlavour{
	os:          "linux",
	defaultPath: defaultSystemdPath,
	validate:    validateSystemdInstance,
	service: func(_ NativeParams, _ int64, name string) (string, string) {
		return "", systemdUnitName(name)
	},
	unitFile: systemdUnitName,
	render:   SystemdUnit,
	start: func(ctx context.Context, conn RemoteHost, inst nativeInstance) error {
		// --force replaces a link left by an earlier deploy; restart starts
		// the unit, or restarts it to pick up a changed unit or config.
		for _, argv := range [][]string{
			{systemctlPath, "--user", "link", "--force", inst.Unit},
			{systemctlPath, "--user", "daemon-reload"},
			{systemctlPath, "--user", "restart", inst.Service},
		} {
			if err := mustSucceed(ctx, conn, argv...); err != nil {
				return err
			}
		}
		return nil
	},
	// stop waits for the unit to exit, up to its TimeoutStopSec; disable
	// removes the link made at deploy. Both are fine to fail when the unit
	// is already gone.
	stop: func(ctx context.Context, conn RemoteHost, name, service string) {
		for _, verb := range []string{"stop", "disable"} {
			if _, err := conn.Exec(ctx, []string{systemctlPath, "--user", verb, service}); err != nil {
				log.FromContext(ctx).Error(err, "systemctl failed", "verb", verb, "exporter", name, "unit", service)
			}
		}
	},
	afterRemove: func(ctx context.Context, conn RemoteHost) {
		if _, err := conn.Exec(ctx, []string{systemctlPath, "--user", "daemon-reload"}); err != nil {
			log.FromContext(ctx).Error(err, "systemctl daemon-reload failed")
		}
	},
	ownsService: func(name, service string) bool {
		return service == systemdUnitName(name)
	},
}

// systemdUnitName is the user unit of an instance.
func systemdUnitName(name string) string {
	return "jumpstarter-" + name + ".service"
}

// validateSystemdInstance keeps every value placed in the unit file free of
// characters systemd would interpret: whitespace and quotes (word
// splitting), backslashes (escapes), % (specifiers) and control characters.
// Host paths that need them are not supported.
func validateSystemdInstance(np NativeParams, inst nativeInstance) error {
	for field, v := range map[string]string{
		"parameters.systemd.jmp":  np.Jmp,
		"parameters.systemd.path": np.Path,
		"instance directory":      inst.Dir,
	} {
		if strings.ContainsAny(v, " \t\"'\\%;") || strings.ContainsFunc(v, func(r rune) bool { return r < 0x20 || r == 0x7f }) {
			return fmt.Errorf("%s contains characters a systemd unit cannot carry unquoted: %q", field, v)
		}
	}
	return nil
}

// SystemdUnit renders the instance's user unit. It mirrors the quadlet
// exporter unit: Restart=on-failure, so an exporter that exits 0 at lease
// end (exitOnLeaseEnd) stays down and is replaced; TimeoutStopSec bounds a
// stop. It has no [Install] section: like the quadlet units it is started,
// not enabled, and after a host reboot the reconciler replaces it.
func SystemdUnit(inst nativeInstance, np NativeParams) string {
	var b strings.Builder
	b.WriteString("[Unit]\n")
	fmt.Fprintf(&b, "Description=Jumpstarter exporter %s\n", inst.Name)
	b.WriteString("\n[Service]\n")
	b.WriteString("Type=exec\n")
	fmt.Fprintf(&b, "ExecStart=%s run --exporter-config %s\n", np.Jmp, inst.Config)
	fmt.Fprintf(&b, "WorkingDirectory=%s\n", inst.Dir)
	fmt.Fprintf(&b, "Environment=PATH=%s\n", np.Path)
	fmt.Fprintf(&b, "Environment=TMPDIR=%s\n", inst.RuntimeDir)
	b.WriteString("Restart=on-failure\n")
	fmt.Fprintf(&b, "TimeoutStopSec=%d\n", nativeStopTimeout)
	fmt.Fprintf(&b, "StandardOutput=append:%s\n", inst.LogPath)
	fmt.Fprintf(&b, "StandardError=append:%s\n", inst.LogPath)
	return b.String()
}
