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
	"bytes"
	"context"
	"encoding/xml"
	"fmt"
	"strings"

	"sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	// DeploymentLaunchd runs each instance as a macOS LaunchAgent (see
	// native.go). No container runtime on macOS gives QEMU HVF.
	DeploymentLaunchd = "launchd"

	// launchctlPath is absolute so an agent can allowlist exactly it.
	launchctlPath = "/bin/launchctl"

	defaultLaunchdPath   = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
	defaultLaunchdDomain = "user"
)

var launchdFlavour = nativeFlavour{
	os:          "macos",
	defaultPath: defaultLaunchdPath,
	validate:    func(NativeParams, nativeInstance) error { return nil },
	service: func(np NativeParams, uid int64, name string) (string, string) {
		domain := fmt.Sprintf("%s/%d", np.Domain, uid)
		return domain, domain + "/" + launchdLabel(name)
	},
	unitFile: func(name string) string { return launchdLabel(name) + ".plist" },
	render:   LaunchAgentPlist,
	start: func(ctx context.Context, conn RemoteHost, inst nativeInstance) error {
		// Not loaded is fine (launchctl exits 3); only a transport failure
		// counts. Booting out first makes bootstrap pick up a changed plist.
		if _, err := conn.Exec(ctx, []string{launchctlPath, "bootout", inst.Service}); err != nil {
			return fmt.Errorf("launchctl bootout %s: %w", inst.Service, err)
		}
		return mustSucceed(ctx, conn, launchctlPath, "bootstrap", inst.Domain, inst.Unit)
	},
	// launchctl bootout waits for the job to exit, up to its ExitTimeOut.
	stop: func(ctx context.Context, conn RemoteHost, name, service string) {
		if _, err := conn.Exec(ctx, []string{launchctlPath, "bootout", service}); err != nil {
			log.FromContext(ctx).Error(err, "failed to boot out LaunchAgent", "exporter", name, "service", service)
		}
	},
	ownsService: func(name, service string) bool {
		return strings.HasSuffix(service, "/"+launchdLabel(name))
	},
}

// launchdLabel is the launchd label of an instance's job.
func launchdLabel(name string) string {
	return "dev.jumpstarter." + name
}

func xmlText(s string) string {
	var b bytes.Buffer
	_ = xml.EscapeText(&b, []byte(s))
	return b.String()
}

// LaunchAgentPlist renders the instance's LaunchAgent. It mirrors the quadlet
// exporter unit: KeepAlive.SuccessfulExit=false is Restart=on-failure, so an
// exporter that exits 0 at lease end (exitOnLeaseEnd) stays down and is
// replaced; ExitTimeOut is TimeoutStopSec. LimitLoadToSessionType=Background
// is what lets an unprivileged account bootstrap it into user/<uid> without
// a login session.
func LaunchAgentPlist(inst nativeInstance, np NativeParams) string {
	var b strings.Builder
	str := func(key, value string) {
		fmt.Fprintf(&b, "\t<key>%s</key>\n\t<string>%s</string>\n", key, xmlText(value))
	}
	b.WriteString(`<?xml version="1.0" encoding="UTF-8"?>` + "\n")
	b.WriteString(`<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">` + "\n")
	b.WriteString(`<plist version="1.0">` + "\n<dict>\n")
	str("Label", launchdLabel(inst.Name))
	b.WriteString("\t<key>ProgramArguments</key>\n\t<array>\n")
	for _, arg := range []string{np.Jmp, "run", "--exporter-config", inst.Config} {
		fmt.Fprintf(&b, "\t\t<string>%s</string>\n", xmlText(arg))
	}
	b.WriteString("\t</array>\n")
	str("WorkingDirectory", inst.Dir)
	b.WriteString("\t<key>EnvironmentVariables</key>\n\t<dict>\n")
	for _, kv := range [][2]string{{"PATH", np.Path}, {"TMPDIR", inst.RuntimeDir}} {
		fmt.Fprintf(&b, "\t\t<key>%s</key>\n\t\t<string>%s</string>\n", kv[0], xmlText(kv[1]))
	}
	b.WriteString("\t</dict>\n")
	b.WriteString("\t<key>RunAtLoad</key>\n\t<true/>\n")
	b.WriteString("\t<key>KeepAlive</key>\n\t<dict>\n\t\t<key>SuccessfulExit</key>\n\t\t<false/>\n\t</dict>\n")
	if np.Domain == "user" {
		str("LimitLoadToSessionType", "Background")
	}
	str("ProcessType", "Standard")
	fmt.Fprintf(&b, "\t<key>ExitTimeOut</key>\n\t<integer>%d</integer>\n", nativeStopTimeout)
	str("StandardOutPath", inst.LogPath)
	str("StandardErrorPath", inst.LogPath)
	b.WriteString("</dict>\n</plist>\n")
	return b.String()
}
