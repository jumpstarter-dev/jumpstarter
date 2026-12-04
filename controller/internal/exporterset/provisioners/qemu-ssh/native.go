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
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"path"
	"strings"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

// Native deployments (JEP-0021) run each instance as a service of the host
// agent's account: `jmp run` from a prebuilt environment on the host, with
// the QEMU driver launching QEMU itself. There is no runtime container and
// no launcher socket, so QEMU can use the host's accelerator directly (HVF
// on macOS, KVM on Linux). The flavours differ only in the service manager:
//
//   - launchd: a LaunchAgent, driven by /bin/launchctl (macOS);
//   - systemd: a user unit, driven by /usr/bin/systemctl --user (Linux).
//
// Each drives its service manager with one absolute command, so the agent's
// allowlist can be exactly that command.

const (
	// AnnotationDeployment records a non-default deployment flavour, so
	// Cleanup tears down what Deploy created.
	AnnotationDeployment = "qemu-ssh.jumpstarter.dev/deployment"

	// AnnotationInstanceDir records the instance's directory on the host.
	AnnotationInstanceDir = "qemu-ssh.jumpstarter.dev/instance-dir"

	// AnnotationService records the instance's service: a launchd service
	// target (user/501/dev.jumpstarter.<exporter>) or a systemd unit
	// (jumpstarter-<exporter>.service).
	AnnotationService = "qemu-ssh.jumpstarter.dev/service"

	// nativeStopTimeout bounds a stop, like TimeoutStopSec in the quadlets.
	nativeStopTimeout = 60
)

// nativeFlavour is one service manager.
type nativeFlavour struct {
	// os is the HostAgent-reported OS the flavour runs on.
	os          string
	defaultPath string
	// validate checks flavour-specific parameters and the instance layout.
	validate func(NativeParams, nativeInstance) error
	// service names the instance's service from its label.
	service  func(np NativeParams, uid int64, name string) (domain, service string)
	unitFile func(name string) string
	render   func(nativeInstance, NativeParams) string
	start    func(context.Context, RemoteHost, nativeInstance) error
	stop     func(ctx context.Context, conn RemoteHost, name, service string)
	// afterRemove, when set, runs once the instance directory is gone.
	afterRemove func(context.Context, RemoteHost)
	// ownsService reports whether a recorded service names this exporter.
	ownsService func(name, service string) bool
}

func nativeFlavourFor(deployment string) (nativeFlavour, bool) {
	switch deployment {
	case DeploymentLaunchd:
		return launchdFlavour, true
	case DeploymentSystemd:
		return systemdFlavour, true
	}
	return nativeFlavour{}, false
}

// NativeParams are the parameters.launchd or parameters.systemd settings.
type NativeParams struct {
	// Jmp is the absolute path of `jmp` in the host's prebuilt environment.
	Jmp string `json:"jmp"`
	// Path is the PATH the instance runs with; QEMU is found through it.
	Path string `json:"path,omitempty"`
	// Domain is the launchd domain, "user" (works without a login session)
	// or "gui". launchd only.
	Domain string `json:"domain,omitempty"`
}

// ParseNative reads and defaults parameters.<deployment>.
func ParseNative(deployment string, mergedParameters map[string]any) (NativeParams, error) {
	f, ok := nativeFlavourFor(deployment)
	if !ok {
		return NativeParams{}, fmt.Errorf("%q is not a native deployment", deployment)
	}
	var np NativeParams
	if raw, ok := mergedParameters[deployment]; ok {
		if m, ok := raw.(map[string]any); ok {
			if _, set := m["portBase"]; set {
				return np, fmt.Errorf("parameters.%s.portBase is gone: per-instance ports come from the "+
					"HostAgent's spec.ports and ${port:NAME} placeholders", deployment)
			}
		}
		data, err := json.Marshal(raw)
		if err != nil {
			return np, fmt.Errorf("marshal parameters.%s: %w", deployment, err)
		}
		if err := json.Unmarshal(data, &np); err != nil {
			return np, fmt.Errorf("parameters.%s: %w", deployment, err)
		}
	}
	if np.Jmp == "" {
		return np, fmt.Errorf("parameters.%s.jmp is required for the %s deployment", deployment, deployment)
	}
	if err := validateHostPath(fmt.Sprintf("parameters.%s.jmp", deployment), np.Jmp); err != nil {
		return np, err
	}
	if np.Path == "" {
		np.Path = f.defaultPath
	}
	if strings.ContainsAny(np.Path, "\x00\r\n") {
		return np, fmt.Errorf("parameters.%s.path contains forbidden characters", deployment)
	}
	if deployment == DeploymentLaunchd {
		switch np.Domain {
		case "":
			np.Domain = defaultLaunchdDomain
		case "user", "gui":
		default:
			return np, fmt.Errorf("parameters.launchd.domain must be \"user\" or \"gui\", got %q", np.Domain)
		}
	} else if np.Domain != "" {
		return np, fmt.Errorf("parameters.%s.domain is only meaningful for launchd", deployment)
	}
	return np, nil
}

// validateHostPath checks that p is a clean absolute path with no control
// characters, so it can be placed in a unit file or passed to a command.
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

// nativeInstance is everything that names one instance on the host.
type nativeInstance struct {
	Flavour string
	Name    string
	Dir     string // <base>/<exporter>
	Unit    string // <dir>/<unit file>
	Config  string // <dir>/exporter.yaml
	LogPath string // <dir>/exporter.log
	// RuntimeDir holds the instance's sockets and is its TMPDIR (QEMU puts
	// its disks and sockets there): <base>/.s/<8 hex of the name's hash>,
	// short so socket paths stay within sun_path, and hidden so the agent
	// does not report it as an instance.
	RuntimeDir string
	Domain     string // launchd: user/<uid> or gui/<uid>
	Service    string // launchd: <domain>/<label>; systemd: <unit name>
}

// runtimeDirFor is an instance's runtime directory. It derives from the
// name alone, so an orphan's can be found without asking the host.
func runtimeDirFor(baseDir, name string) string {
	sum := sha256.Sum256([]byte(name))
	return path.Join(baseDir, ".s", hex.EncodeToString(sum[:4]))
}

func newNativeInstance(
	deployment, baseDir string,
	uid int64,
	name string,
	np NativeParams,
) (nativeInstance, error) {
	f, ok := nativeFlavourFor(deployment)
	if !ok {
		return nativeInstance{}, fmt.Errorf("%q is not a native deployment", deployment)
	}
	if err := validateHostPath("base directory", baseDir); err != nil {
		return nativeInstance{}, err
	}
	dir := path.Join(baseDir, name)
	domain, service := f.service(np, uid, name)
	inst := nativeInstance{
		Flavour:    deployment,
		Name:       name,
		Dir:        dir,
		Unit:       path.Join(dir, f.unitFile(name)),
		Config:     path.Join(dir, "exporter.yaml"),
		LogPath:    path.Join(dir, "exporter.log"),
		RuntimeDir: runtimeDirFor(baseDir, name),
		Domain:     domain,
		Service:    service,
	}
	if n := len(inst.RuntimeDir) + qemuSocketOverhead; n > maxSunPath {
		return nativeInstance{}, fmt.Errorf("base directory %s is too long: the QEMU driver's sockets "+
			"would be %d bytes, more than the %d a Unix socket path allows; use a base directory of at "+
			"most %d characters", baseDir, n, maxSunPath, maxSunPath-(len(inst.RuntimeDir)-len(baseDir))-qemuSocketOverhead)
	}
	if err := f.validate(np, inst); err != nil {
		return nativeInstance{}, err
	}
	return inst, nil
}

// nativeTarget resolves the instance from a HostAgent's report.
func nativeTarget(
	agent *jumpstarterdevv1alpha1.HostAgent,
	deployment, name string,
	np NativeParams,
) (nativeInstance, error) {
	f, _ := nativeFlavourFor(deployment)
	st := agent.Status
	if st.OS == "" || st.BaseDir == "" || st.UID == nil {
		return nativeInstance{}, fmt.Errorf(
			"host agent %s/%s has not reported its OS, base directory and uid yet: %w",
			agent.Namespace, agent.Name, ErrHostUnavailable)
	}
	if st.OS != f.os {
		return nativeInstance{}, fmt.Errorf("the %s deployment needs a %s host; host agent %s/%s runs %s",
			deployment, f.os, agent.Namespace, agent.Name, st.OS)
	}
	return newNativeInstance(deployment, st.BaseDir, *st.UID, name, np)
}

// nativeEnrich: QEMU is launched by the driver, and instances share the
// host's network stack, so the default SSH forward and tcp driver use the
// instance's ${port:ssh}. Firmware paths are left to the template: they
// differ between hosts.
func nativeEnrich() enrichOptions {
	return enrichOptions{sshPort: "${port:ssh}"}
}

// nativeEnv is where a native instance's placeholders resolve.
func nativeEnv(inst nativeInstance, slot int, ranges hostRanges) instanceEnv {
	return instanceEnv{Slot: slot, Ranges: ranges, SocketDir: inst.RuntimeDir, Shared: true}
}

// deployNative deploys one instance as a service. Every step is idempotent,
// so a retried Deploy converges.
func (p *Provisioner) deployNative(
	ctx context.Context,
	conn RemoteHost,
	es *virtualtargetv1alpha1.ExporterSet,
	mergedParameters map[string]any,
	exporter *jumpstarterdevv1alpha1.Exporter,
	caBundle string,
	inst nativeInstance,
	np NativeParams,
	env instanceEnv,
) error {
	f, _ := nativeFlavourFor(inst.Flavour)
	logger := log.FromContext(ctx).WithValues("exporter", exporter.Name, "service", inst.Service)

	for _, dir := range []string{inst.Dir, inst.RuntimeDir} {
		if err := conn.MkdirAll(ctx, dir); err != nil {
			return fmt.Errorf("mkdir %s: %w", dir, err)
		}
	}

	config, err := p.buildExporterConfigWith(ctx, es, exporter, caBundle, mergedParameters, nativeEnrich(), &env)
	if err != nil {
		return fmt.Errorf("build exporter config: %w", err)
	}
	if changed, diff, err := conn.ReconcileFile(ctx, inst.Config, config); err != nil {
		return fmt.Errorf("reconcile exporter config: %w", err)
	} else if changed {
		logger.Info("exporter config written", "path", inst.Config, "diff", diff)
	}

	if changed, diff, err := conn.ReconcileFile(ctx, inst.Unit, f.render(inst, np)); err != nil {
		return fmt.Errorf("reconcile %s unit: %w", inst.Flavour, err)
	} else if changed {
		logger.Info("service definition written", "path", inst.Unit, "diff", diff)
	}

	if err := f.start(ctx, conn, inst); err != nil {
		return err
	}
	logger.Info("instance started", "deployment", inst.Flavour, "slot", env.Slot)
	return nil
}

// teardownNative stops the instance's service and removes its directory.
//
// service and dir come from annotations on the Exporter, so they must name
// this exporter's service and directory; anything else is skipped rather
// than acted on. (The agent additionally confines removal to its base
// directory.)
func (p *Provisioner) teardownNative(ctx context.Context, conn RemoteHost, deployment, name, service, dir string) {
	logger := log.FromContext(ctx).WithValues("exporter", name, "deployment", deployment)
	f, ok := nativeFlavourFor(deployment)
	if !ok {
		logger.Error(nil, "unknown deployment flavour recorded, not tearing down")
		return
	}
	if service != "" && !f.ownsService(name, service) {
		logger.Error(nil, "service annotation does not name this exporter, not stopping it", "service", service)
		service = ""
	}
	if dir != "" && (validateHostPath("instance directory", dir) != nil || path.Base(dir) != name) {
		logger.Error(nil, "instance directory annotation does not name this exporter, not removing it", "dir", dir)
		dir = ""
	}
	if service != "" {
		f.stop(ctx, conn, name, service)
	}
	if dir != "" {
		for _, d := range []string{dir, runtimeDirFor(path.Dir(dir), name)} {
			if err := conn.RemoveAll(ctx, d); err != nil {
				logger.Error(err, "failed to remove instance directory", "dir", d)
			}
		}
	}
	if service != "" && f.afterRemove != nil {
		f.afterRemove(ctx, conn)
	}
}

// removeOrphan tears down an instance the host reports but no Exporter is
// assigned to, for example one whose Cleanup could not reach the host. It
// fails if the instance's directories could not be removed, so the slot
// and ports it may still hold are not handed out again. uid is the agent's,
// which launchd service targets contain.
func (p *Provisioner) removeOrphan(
	ctx context.Context,
	conn RemoteHost,
	deployment, baseDir string,
	uid int64,
	name string,
) error {
	f, ok := nativeFlavourFor(deployment)
	if !ok {
		return fmt.Errorf("%q is not a native deployment", deployment)
	}
	dir := path.Join(baseDir, name)
	if validateHostPath("instance directory", dir) != nil || path.Base(dir) != name {
		return fmt.Errorf("host reported an instance with an unusable name %q", name)
	}
	log.FromContext(ctx).Info("removing orphaned instance", "instance", name, "deployment", deployment)
	// An orphan has no Exporter recording which launchd domain it used, so
	// stop it in both; stopping a job that is not loaded is harmless.
	domains := []string{""}
	if deployment == DeploymentLaunchd {
		domains = []string{"user", "gui"}
	}
	for _, d := range domains {
		_, service := f.service(NativeParams{Domain: d}, uid, name)
		f.stop(ctx, conn, name, service)
	}
	for _, d := range []string{dir, runtimeDirFor(baseDir, name)} {
		if err := conn.RemoveAll(ctx, d); err != nil {
			return fmt.Errorf("remove orphaned instance %s: %w", d, err)
		}
	}
	if f.afterRemove != nil {
		f.afterRemove(ctx, conn)
	}
	return nil
}

// mustSucceed runs argv and fails on a non-zero exit.
func mustSucceed(ctx context.Context, conn RemoteHost, argv ...string) error {
	res, err := conn.Exec(ctx, argv)
	if err != nil {
		return fmt.Errorf("%s: %w", strings.Join(argv, " "), err)
	}
	if res.ExitCode != 0 {
		return fmt.Errorf("%s: exit %d: %s", strings.Join(argv, " "), res.ExitCode, strings.TrimSpace(res.Stderr))
	}
	return nil
}
