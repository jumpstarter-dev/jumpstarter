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
	"encoding/json"
	"encoding/xml"
	"fmt"
	"path"
	"strings"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	// DeploymentLaunchd runs each instance as a macOS LaunchAgent running
	// `jmp run` natively from a prebuilt environment on the host; the QEMU
	// driver launches QEMU itself, so it can use HVF. There is no runtime
	// container and no launcher socket (JEP-0021).
	DeploymentLaunchd = "launchd"

	// AnnotationDeployment records a non-default deployment flavour, so
	// Cleanup tears down what Deploy created.
	AnnotationDeployment = "qemu-ssh.jumpstarter.dev/deployment"

	// AnnotationInstanceDir records the instance's directory on the host.
	AnnotationInstanceDir = "qemu-ssh.jumpstarter.dev/instance-dir"

	// AnnotationLaunchdService records the instance's launchd service
	// target, e.g. user/501/dev.jumpstarter.<exporter>.
	AnnotationLaunchdService = "qemu-ssh.jumpstarter.dev/launchd-service"

	// launchctlPath is absolute so an agent can allowlist exactly it.
	launchctlPath = "/bin/launchctl"

	defaultLaunchdPath     = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
	defaultLaunchdDomain   = "user"
	defaultLaunchdPortBase = 22200

	// launchdExitTimeout bounds a stop, like TimeoutStopSec in the quadlets.
	launchdExitTimeout = 60
)

// LaunchdParams are the parameters.launchd settings.
type LaunchdParams struct {
	// Jmp is the absolute path of `jmp` in the host's prebuilt environment.
	Jmp string `json:"jmp"`
	// Path is the PATH the instance runs with; QEMU is found through it.
	Path string `json:"path,omitempty"`
	// Domain is the launchd domain: "user" (works without a login session)
	// or "gui".
	Domain string `json:"domain,omitempty"`
	// PortBase is the host port of slot 0's guest SSH forward.
	PortBase int `json:"portBase,omitempty"`
}

// ParseLaunchd reads and defaults parameters.launchd.
func ParseLaunchd(mergedParameters map[string]any) (LaunchdParams, error) {
	var lp LaunchdParams
	if raw, ok := mergedParameters["launchd"]; ok {
		data, err := json.Marshal(raw)
		if err != nil {
			return lp, fmt.Errorf("marshal parameters.launchd: %w", err)
		}
		if err := json.Unmarshal(data, &lp); err != nil {
			return lp, fmt.Errorf("parameters.launchd: %w", err)
		}
	}
	if lp.Jmp == "" {
		return lp, fmt.Errorf("parameters.launchd.jmp is required for the launchd deployment")
	}
	if lp.Path == "" {
		lp.Path = defaultLaunchdPath
	}
	switch lp.Domain {
	case "":
		lp.Domain = defaultLaunchdDomain
	case "user", "gui":
	default:
		return lp, fmt.Errorf("parameters.launchd.domain must be \"user\" or \"gui\", got %q", lp.Domain)
	}
	if lp.PortBase == 0 {
		lp.PortBase = defaultLaunchdPortBase
	}
	if lp.PortBase < 1024 || lp.PortBase > 65535 {
		return lp, fmt.Errorf("parameters.launchd.portBase %d is out of range", lp.PortBase)
	}
	if err := validateHostPath("parameters.launchd.jmp", lp.Jmp); err != nil {
		return lp, err
	}
	if strings.ContainsAny(lp.Path, "\x00\r\n") {
		return lp, fmt.Errorf("parameters.launchd.path contains forbidden characters")
	}
	return lp, nil
}

// validateHostPath checks that p is a clean absolute path with no control
// characters, so it can be placed in a plist or passed to launchctl.
func validateHostPath(field, p string) error {
	if !path.IsAbs(p) || path.Clean(p) != p {
		return fmt.Errorf("%s must be a clean absolute path, got %q", field, p)
	}
	for _, r := range p {
		if r < 0x20 || r == 0x7f {
			return fmt.Errorf("%s contains a control character: %q", field, p)
		}
	}
	return nil
}

// launchdLabel is the launchd label of an instance's job.
func launchdLabel(name string) string {
	return "dev.jumpstarter." + name
}

// launchdInstance is everything that names one instance on the host.
type launchdInstance struct {
	Name    string
	Dir     string // <base>/<exporter>
	Label   string
	Plist   string // <dir>/<label>.plist
	Config  string // <dir>/exporter.yaml
	TmpDir  string // <dir>/tmp
	LogPath string // <dir>/exporter.log
	Domain  string // user/<uid> or gui/<uid>
	Service string // <domain>/<label>
	Port    int    // guest SSH forward on the host
}

func newLaunchdInstance(baseDir string, uid int64, name string, slot int, lp LaunchdParams) (launchdInstance, error) {
	if err := validateHostPath("base directory", baseDir); err != nil {
		return launchdInstance{}, err
	}
	dir := path.Join(baseDir, name)
	label := launchdLabel(name)
	domain := fmt.Sprintf("%s/%d", lp.Domain, uid)
	port := lp.PortBase + slot
	if port > 65535 {
		return launchdInstance{}, fmt.Errorf("slot %d puts the SSH forward past port 65535", slot)
	}
	return launchdInstance{
		Name:    name,
		Dir:     dir,
		Label:   label,
		Plist:   path.Join(dir, label+".plist"),
		Config:  path.Join(dir, "exporter.yaml"),
		TmpDir:  path.Join(dir, "tmp"),
		LogPath: path.Join(dir, "exporter.log"),
		Domain:  domain,
		Service: domain + "/" + label,
		Port:    port,
	}, nil
}

// launchdEnrich: QEMU is launched by the driver, and instances share the
// host's network stack, so each gets its own SSH forward port.
func launchdEnrich(port int) enrichOptions {
	return enrichOptions{sshPort: port}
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
func LaunchAgentPlist(inst launchdInstance, lp LaunchdParams) string {
	var b strings.Builder
	str := func(key, value string) {
		fmt.Fprintf(&b, "\t<key>%s</key>\n\t<string>%s</string>\n", key, xmlText(value))
	}
	b.WriteString(`<?xml version="1.0" encoding="UTF-8"?>` + "\n")
	b.WriteString(`<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">` + "\n")
	b.WriteString(`<plist version="1.0">` + "\n<dict>\n")
	str("Label", inst.Label)
	b.WriteString("\t<key>ProgramArguments</key>\n\t<array>\n")
	for _, arg := range []string{lp.Jmp, "run", "--exporter-config", inst.Config} {
		fmt.Fprintf(&b, "\t\t<string>%s</string>\n", xmlText(arg))
	}
	b.WriteString("\t</array>\n")
	str("WorkingDirectory", inst.Dir)
	b.WriteString("\t<key>EnvironmentVariables</key>\n\t<dict>\n")
	for _, kv := range [][2]string{{"PATH", lp.Path}, {"TMPDIR", inst.TmpDir}} {
		fmt.Fprintf(&b, "\t\t<key>%s</key>\n\t\t<string>%s</string>\n", kv[0], xmlText(kv[1]))
	}
	b.WriteString("\t</dict>\n")
	b.WriteString("\t<key>RunAtLoad</key>\n\t<true/>\n")
	b.WriteString("\t<key>KeepAlive</key>\n\t<dict>\n\t\t<key>SuccessfulExit</key>\n\t\t<false/>\n\t</dict>\n")
	if lp.Domain == "user" {
		str("LimitLoadToSessionType", "Background")
	}
	str("ProcessType", "Standard")
	fmt.Fprintf(&b, "\t<key>ExitTimeOut</key>\n\t<integer>%d</integer>\n", launchdExitTimeout)
	str("StandardOutPath", inst.LogPath)
	str("StandardErrorPath", inst.LogPath)
	b.WriteString("</dict>\n</plist>\n")
	return b.String()
}

// launchdTarget resolves the instance from a HostAgent's report.
func launchdTarget(
	agent *jumpstarterdevv1alpha1.HostAgent,
	name string,
	slot int,
	lp LaunchdParams,
) (launchdInstance, error) {
	st := agent.Status
	if st.OS == "" || st.BaseDir == "" || st.UID == nil {
		return launchdInstance{}, fmt.Errorf("host agent %s/%s has not reported its OS, base directory and uid yet: %w",
			agent.Namespace, agent.Name, ErrHostUnavailable)
	}
	if st.OS != "macos" {
		return launchdInstance{}, fmt.Errorf("the launchd deployment needs a macOS host; host agent %s/%s runs %s",
			agent.Namespace, agent.Name, st.OS)
	}
	return newLaunchdInstance(st.BaseDir, *st.UID, name, slot, lp)
}

// deployLaunchd deploys one instance as a LaunchAgent. Every step is
// idempotent, so a retried Deploy converges: the job is booted out (if it
// was loaded) and bootstrapped again from the current plist.
func (p *Provisioner) deployLaunchd(
	ctx context.Context,
	conn RemoteHost,
	es *virtualtargetv1alpha1.ExporterSet,
	mergedParameters map[string]any,
	exporter *jumpstarterdevv1alpha1.Exporter,
	caBundle string,
	inst launchdInstance,
	lp LaunchdParams,
) error {
	logger := log.FromContext(ctx).WithValues("exporter", exporter.Name, "service", inst.Service)

	if err := conn.MkdirAll(ctx, inst.TmpDir); err != nil {
		return fmt.Errorf("mkdir %s: %w", inst.TmpDir, err)
	}

	config, err := p.buildExporterConfigWith(ctx, es, exporter, caBundle, mergedParameters, launchdEnrich(inst.Port))
	if err != nil {
		return fmt.Errorf("build exporter config: %w", err)
	}
	if changed, diff, err := conn.ReconcileFile(ctx, inst.Config, config); err != nil {
		return fmt.Errorf("reconcile exporter config: %w", err)
	} else if changed {
		logger.Info("exporter config written", "path", inst.Config, "diff", diff)
	}

	if changed, diff, err := conn.ReconcileFile(ctx, inst.Plist, LaunchAgentPlist(inst, lp)); err != nil {
		return fmt.Errorf("reconcile LaunchAgent: %w", err)
	} else if changed {
		logger.Info("LaunchAgent written", "path", inst.Plist, "diff", diff)
	}

	// Not loaded is fine (launchctl exits 3); only a transport failure counts.
	if _, err := conn.Exec(ctx, []string{launchctlPath, "bootout", inst.Service}); err != nil {
		return fmt.Errorf("launchctl bootout %s: %w", inst.Service, err)
	}
	res, err := conn.Exec(ctx, []string{launchctlPath, "bootstrap", inst.Domain, inst.Plist})
	if err != nil {
		return fmt.Errorf("launchctl bootstrap %s: %w", inst.Service, err)
	}
	if res.ExitCode != 0 {
		return fmt.Errorf("launchctl bootstrap %s %s: exit %d: %s",
			inst.Domain, inst.Plist, res.ExitCode, strings.TrimSpace(res.Stderr))
	}
	logger.Info("LaunchAgent bootstrapped", "port", inst.Port)
	return nil
}

// teardownLaunchd stops the instance's job and removes its directory.
// launchctl bootout waits for the job to exit, up to its ExitTimeOut.
//
// service and dir come from annotations on the Exporter, so they must name
// this exporter's job and directory; anything else is skipped rather than
// removed. (The agent additionally confines removal to its base directory.)
func (p *Provisioner) teardownLaunchd(ctx context.Context, conn RemoteHost, name, service, dir string) {
	logger := log.FromContext(ctx).WithValues("exporter", name)
	if service != "" && !strings.HasSuffix(service, "/"+launchdLabel(name)) {
		logger.Error(nil, "launchd service annotation does not name this exporter, not booting it out",
			"service", service)
		service = ""
	}
	if dir != "" && (validateHostPath("instance directory", dir) != nil || path.Base(dir) != name) {
		logger.Error(nil, "instance directory annotation does not name this exporter, not removing it",
			"dir", dir)
		dir = ""
	}
	if service != "" {
		if _, err := conn.Exec(ctx, []string{launchctlPath, "bootout", service}); err != nil {
			logger.Error(err, "failed to boot out LaunchAgent", "service", service)
		}
	}
	if dir != "" {
		if err := conn.RemoveAll(ctx, dir); err != nil {
			logger.Error(err, "failed to remove instance directory", "dir", dir)
		}
	}
}
