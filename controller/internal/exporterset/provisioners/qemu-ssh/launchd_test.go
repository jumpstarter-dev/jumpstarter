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
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

func launchdParams() map[string]any {
	return map[string]any{
		"jmp":  "/Users/jumpstarter/venv/bin/jmp",
		"path": "/opt/homebrew/bin:/usr/bin:/bin",
	}
}

func testInstance(t *testing.T) (nativeInstance, NativeParams) {
	t.Helper()
	lp, err := ParseNative(DeploymentLaunchd, map[string]any{"launchd": launchdParams()})
	if err != nil {
		t.Fatal(err)
	}
	inst, err := newNativeInstance(DeploymentLaunchd, "/Users/jumpstarter/instances", 501, "aarch64-pool-x7k2p", lp)
	if err != nil {
		t.Fatal(err)
	}
	return inst, lp
}

func TestParseLaunchd(t *testing.T) {
	lp, err := ParseNative(DeploymentLaunchd, map[string]any{"launchd": map[string]any{"jmp": "/opt/j/bin/jmp"}})
	if err != nil {
		t.Fatal(err)
	}
	if lp.Domain != "user" || lp.Path != defaultLaunchdPath {
		t.Errorf("defaults: %+v", lp)
	}
	for name, params := range map[string]map[string]any{
		"missing jmp":    {},
		"relative jmp":   {"jmp": "venv/bin/jmp"},
		"unclean jmp":    {"jmp": "/opt/../bin/jmp"},
		"newline jmp":    {"jmp": "/opt/jmp\nx"},
		"bad domain":     {"jmp": "/opt/jmp", "domain": "system"},
		"portBase moved": {"jmp": "/opt/jmp", "portBase": float64(22200)},
		"newline path":   {"jmp": "/opt/jmp", "path": "/bin\n/x"},
	} {
		if _, err := ParseNative(DeploymentLaunchd, map[string]any{"launchd": params}); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestLaunchdInstanceLayout(t *testing.T) {
	inst, _ := testInstance(t)
	want := nativeInstance{
		Flavour:    DeploymentLaunchd,
		Name:       "aarch64-pool-x7k2p",
		Dir:        "/Users/jumpstarter/instances/aarch64-pool-x7k2p",
		Unit:       "/Users/jumpstarter/instances/aarch64-pool-x7k2p/dev.jumpstarter.aarch64-pool-x7k2p.plist",
		Config:     "/Users/jumpstarter/instances/aarch64-pool-x7k2p/exporter.yaml",
		LogPath:    "/Users/jumpstarter/instances/aarch64-pool-x7k2p/exporter.log",
		Domain:     "user/501",
		Service:    "user/501/dev.jumpstarter.aarch64-pool-x7k2p",
		RuntimeDir: "/Users/jumpstarter/instances/.s/1f044e63",
	}
	if inst != want {
		t.Errorf("instance\n got %+v\nwant %+v", inst, want)
	}
}

func TestLaunchAgentPlist_golden(t *testing.T) {
	inst, lp := testInstance(t)
	assertGolden(t, "launchd_agent.plist.golden", LaunchAgentPlist(inst, lp))
}

func TestLaunchAgentPlist_isValidPlist(t *testing.T) {
	plutil, err := exec.LookPath("plutil")
	if err != nil {
		t.Skip("plutil is only on macOS")
	}
	inst, lp := testInstance(t)
	// Characters that must be escaped in XML.
	lp.Path = "/opt/a&b/<bin>:/usr/bin"
	f := filepath.Join(t.TempDir(), "agent.plist")
	if err := os.WriteFile(f, []byte(LaunchAgentPlist(inst, lp)), 0o600); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command(plutil, "-lint", f).CombinedOutput(); err != nil {
		t.Fatalf("plutil -lint: %v\n%s", err, out)
	}
	out, err := exec.Command(plutil, "-convert", "json", "-o", "-", f).Output()
	if err != nil {
		t.Fatal(err)
	}
	var parsed map[string]any
	if err := json.Unmarshal(out, &parsed); err != nil {
		t.Fatal(err)
	}
	env := parsed["EnvironmentVariables"].(map[string]any)
	if env["PATH"] != lp.Path {
		t.Errorf("PATH round-tripped as %q", env["PATH"])
	}
	if parsed["LimitLoadToSessionType"] != "Background" {
		t.Error("user-domain job must be a Background session job")
	}
}

func TestLaunchAgentPlist_guiDomainHasNoSessionType(t *testing.T) {
	inst, lp := testInstance(t)
	lp.Domain = "gui"
	if strings.Contains(LaunchAgentPlist(inst, lp), "LimitLoadToSessionType") {
		t.Error("gui-domain job restricted to Background sessions")
	}
}

func TestLaunchdEnrichment(t *testing.T) {
	_, es, params, _, exporter := sshGoldenFixture(t)
	params["deployment"] = DeploymentLaunchd
	params["launchd"] = launchdParams()
	exporter.Annotations = map[string]string{AnnotationSlot: "4"}

	drivers, err := (&Provisioner{}).EnrichExporterExport(context.Background(), nil,
		es.Spec.Template.Spec.Drivers, params, exporter)
	if err != nil {
		t.Fatal(err)
	}
	byName := map[string]map[string]any{}
	for _, d := range drivers {
		var c map[string]any
		if d.Config != nil {
			_ = json.Unmarshal(d.Config.Raw, &c)
		}
		byName[d.Name] = c
	}
	q := byName["qemu"]
	if _, ok := q["launcher_socket"]; ok {
		t.Error("launchd instance must launch QEMU itself")
	}
	if _, ok := q["default_partitions"]; ok {
		t.Error("Linux firmware paths defaulted on macOS")
	}
	// Unplaced (no HostAgent to read ranges from), the forward and the tcp
	// driver carry the instance's ${port:ssh} until it is placed.
	ssh := q["hostfwd"].(map[string]any)["ssh"].(map[string]any)
	if ssh["hostport"] != "${port:ssh}" {
		t.Errorf("hostfwd port %v, want the ${port:ssh} placeholder", ssh["hostport"])
	}
	if byName["tcp"]["port"] != "${port:ssh}" {
		t.Errorf("tcp driver port %v", byName["tcp"]["port"])
	}

	// The quadlet default is untouched.
	delete(params, "deployment")
	drivers, err = (&Provisioner{}).EnrichExporterExport(context.Background(), nil,
		es.Spec.Template.Spec.Drivers, params, exporter)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(drivers[0].Config.Raw), launcherSocketPath) {
		t.Error("quadlet enrichment lost the launcher socket")
	}
}

func newLaunchdFixture(t *testing.T, mutate func(*jumpstarterdevv1alpha1.HostAgent)) *agentDeployFixture {
	t.Helper()
	f := newAgentDeployFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Status.OS = "macos"
		a.Status.BaseDir = "/Users/jumpstarter/instances"
		a.Status.UID = new(int64(501))
		if mutate != nil {
			mutate(a)
		}
	})
	f.params["deployment"] = DeploymentLaunchd
	f.params["launchd"] = launchdParams()
	return f
}

func TestLaunchdDeploy_transcript(t *testing.T) {
	f := newLaunchdFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	assertGolden(t, "launchd_deploy.golden", f.host.transcript())

	ann := f.stored(t).Annotations
	for k, want := range map[string]string{
		AnnotationDeployment:  DeploymentLaunchd,
		AnnotationInstanceDir: "/Users/jumpstarter/instances/aarch64-pool-x7k2p",
		AnnotationService:     "user/501/dev.jumpstarter.aarch64-pool-x7k2p",
		AnnotationSlot:        "0",
	} {
		if ann[k] != want {
			t.Errorf("annotation %s = %q, want %q", k, ann[k], want)
		}
	}
	for _, op := range f.host.ops {
		if strings.HasPrefix(op, "run ") {
			t.Errorf("launchd deploy used a shell command, which an allowlist refuses: %s", op)
		}
	}
}

func TestLaunchdDeploy_bootstrapFailureFails(t *testing.T) {
	f := newLaunchdFixture(t, nil)
	f.host.execResult = func(argv []string) CommandResult {
		if len(argv) > 1 && argv[1] == "bootstrap" {
			return CommandResult{ExitCode: 5, Stderr: "Bootstrap failed: 5: Input/output error"}
		}
		return CommandResult{ExitCode: 3} // bootout of a job that isn't loaded
	}
	err := f.deploy()
	if err == nil || !strings.Contains(err.Error(), "Input/output error") {
		t.Fatalf("err = %v", err)
	}
	if _, ok := f.stored(t).Annotations[AnnotationDeployedAt]; ok {
		t.Error("marked deployed after a failed bootstrap")
	}
}

func TestLaunchdDeploy_refusesNonMacHost(t *testing.T) {
	f := newLaunchdFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) { a.Status.OS = "linux" })
	if err := f.deploy(); err == nil || !strings.Contains(err.Error(), "needs a macos host") {
		t.Fatalf("err = %v", err)
	}
	if len(f.host.ops) != 0 {
		t.Fatal("touched a Linux host with the launchd flavour")
	}
}

func TestLaunchdDeploy_waitsForAgentReport(t *testing.T) {
	f := newLaunchdFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) { a.Status.BaseDir = "" })
	if err := f.deploy(); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
}

func TestLaunchdDeploy_overSSHIsRefused(t *testing.T) {
	p, es, params, images, exporter := sshGoldenFixture(t)
	params["deployment"] = DeploymentLaunchd
	err := p.Deploy(context.Background(), es, nil, params, images, exporter, "")
	if err == nil || !strings.Contains(err.Error(), "transport") {
		t.Fatalf("err = %v", err)
	}
}

func TestLaunchdCleanup_transcript(t *testing.T) {
	f := newLaunchdFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	f.host.ops = nil
	if err := f.p.Cleanup(context.Background(), f.es, f.stored(t)); err != nil {
		t.Fatal(err)
	}
	want := "exec /bin/launchctl bootout user/501/dev.jumpstarter.aarch64-pool-x7k2p\n" +
		"remove-all /Users/jumpstarter/instances/aarch64-pool-x7k2p\n" +
		"remove-all " + runtimeDirFor("/Users/jumpstarter/instances", "aarch64-pool-x7k2p") + "\n"
	if got := f.host.transcript(); got != want {
		t.Errorf("teardown\n got %q\nwant %q", got, want)
	}
}

func TestLaunchdTeardown_ignoresTamperedAnnotations(t *testing.T) {
	host := newRecordingHost()
	(&Provisioner{}).teardownNative(context.Background(), host, DeploymentLaunchd, "aarch64-pool-x7k2p",
		"user/501/com.example.other", "/Users/jumpstarter")
	if len(host.ops) != 0 {
		t.Fatalf("acted on annotations naming something else: %v", host.ops)
	}
}
