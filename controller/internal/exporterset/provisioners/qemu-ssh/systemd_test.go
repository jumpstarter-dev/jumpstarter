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
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

func systemdParams() map[string]any {
	return map[string]any{"jmp": "/home/jumpstarter/venv/bin/jmp"}
}

func newSystemdFixture(t *testing.T, mutate func(*jumpstarterdevv1alpha1.HostAgent)) *agentDeployFixture {
	t.Helper()
	f := newAgentDeployFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Status.OS = "linux"
		a.Status.BaseDir = "/home/jumpstarter/instances"
		a.Status.UID = new(int64(1000))
		if mutate != nil {
			mutate(a)
		}
	})
	f.params["deployment"] = DeploymentSystemd
	f.params["systemd"] = systemdParams()
	return f
}

func TestParseSystemd(t *testing.T) {
	np, err := ParseNative(DeploymentSystemd, map[string]any{"systemd": systemdParams()})
	if err != nil {
		t.Fatal(err)
	}
	if np.Path != defaultSystemdPath {
		t.Errorf("defaults: %+v", np)
	}
	if _, err := ParseNative(DeploymentSystemd, map[string]any{}); err == nil {
		t.Error("missing jmp accepted")
	}
	if _, err := ParseNative(DeploymentSystemd, map[string]any{
		"systemd": map[string]any{"jmp": "/opt/jmp", "domain": "user"},
	}); err == nil {
		t.Error("launchd-only domain accepted for systemd")
	}
}

func TestSystemdUnit_golden(t *testing.T) {
	np, err := ParseNative(DeploymentSystemd, map[string]any{"systemd": systemdParams()})
	if err != nil {
		t.Fatal(err)
	}
	inst, err := newNativeInstance(DeploymentSystemd, "/home/jumpstarter/instances", 1000, "aarch64-pool-x7k2p", np)
	if err != nil {
		t.Fatal(err)
	}
	if inst.Unit != "/home/jumpstarter/instances/aarch64-pool-x7k2p/jumpstarter-aarch64-pool-x7k2p.service" ||
		inst.Service != "jumpstarter-aarch64-pool-x7k2p.service" ||
		!strings.HasPrefix(inst.RuntimeDir, "/home/jumpstarter/instances/.s/") {
		t.Errorf("instance %+v", inst)
	}
	assertGolden(t, "systemd_unit.golden", SystemdUnit(inst, np))
}

func TestSystemdUnit_refusesValuesSystemdWouldInterpret(t *testing.T) {
	for name, tc := range map[string]struct{ base, jmp, path string }{
		"space in base":    {"/home/j s/instances", "/opt/jmp", ""},
		"percent in jmp":   {"/home/j/instances", "/opt/%h/jmp", ""},
		"quote in path":    {"/home/j/instances", "/opt/jmp", `/usr/bin:"/x"`},
		"backslash in jmp": {"/home/j/instances", `/opt/j\mp`, ""},
		"semicolon":        {"/home/j/instances", "/opt/jmp", "/bin;/x"},
	} {
		params := map[string]any{"jmp": tc.jmp}
		if tc.path != "" {
			params["path"] = tc.path
		}
		np, err := ParseNative(DeploymentSystemd, map[string]any{"systemd": params})
		if err != nil {
			continue // refused at parse time is fine too
		}
		if _, err := newNativeInstance(DeploymentSystemd, tc.base, 1000, "x", np); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestSystemdDeploy_transcript(t *testing.T) {
	f := newSystemdFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	assertGolden(t, "systemd_deploy.golden", f.host.transcript())

	ann := f.stored(t).Annotations
	for k, want := range map[string]string{
		AnnotationDeployment:  DeploymentSystemd,
		AnnotationInstanceDir: "/home/jumpstarter/instances/aarch64-pool-x7k2p",
		AnnotationService:     "jumpstarter-aarch64-pool-x7k2p.service",
	} {
		if ann[k] != want {
			t.Errorf("annotation %s = %q, want %q", k, ann[k], want)
		}
	}
	for _, op := range f.host.ops {
		if strings.HasPrefix(op, "run ") {
			t.Errorf("systemd deploy used a shell command, which an allowlist refuses: %s", op)
		}
		if strings.HasPrefix(op, "exec ") && !strings.HasPrefix(op, "exec "+systemctlPath+" --user ") {
			t.Errorf("systemd deploy ran something other than systemctl --user: %s", op)
		}
	}
}

func TestSystemdDeploy_failedStartFails(t *testing.T) {
	f := newSystemdFixture(t, nil)
	f.host.execResult = func(argv []string) CommandResult {
		if argv[len(argv)-2] == "restart" {
			return CommandResult{ExitCode: 1, Stderr: "Failed to connect to bus: No medium found"}
		}
		return CommandResult{}
	}
	if err := f.deploy(); err == nil || !strings.Contains(err.Error(), "Failed to connect to bus") {
		t.Fatalf("err = %v", err)
	}
	if _, ok := f.stored(t).Annotations[AnnotationDeployedAt]; ok {
		t.Error("marked deployed after a failed start")
	}
}

func TestSystemdDeploy_refusesNonLinuxHost(t *testing.T) {
	f := newSystemdFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) { a.Status.OS = "macos" })
	if err := f.deploy(); err == nil || !strings.Contains(err.Error(), "needs a linux host") {
		t.Fatalf("err = %v", err)
	}
	if len(f.host.ops) != 0 {
		t.Fatal("touched a macOS host with the systemd flavour")
	}
}

func TestSystemdDeploy_overSSHIsRefused(t *testing.T) {
	p, es, params, images, exporter := sshGoldenFixture(t)
	params["deployment"] = DeploymentSystemd
	if err := p.Deploy(context.Background(), es, nil, params, images, exporter, ""); err == nil ||
		!strings.Contains(err.Error(), "transport") {
		t.Fatalf("err = %v", err)
	}
}

func TestSystemdCleanup_transcript(t *testing.T) {
	f := newSystemdFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	f.host.ops = nil
	if err := f.p.Cleanup(context.Background(), f.es, f.stored(t)); err != nil {
		t.Fatal(err)
	}
	want := strings.Join([]string{
		"exec /usr/bin/systemctl --user stop jumpstarter-aarch64-pool-x7k2p.service",
		"exec /usr/bin/systemctl --user disable jumpstarter-aarch64-pool-x7k2p.service",
		"remove-all /home/jumpstarter/instances/aarch64-pool-x7k2p",
		"remove-all " + runtimeDirFor("/home/jumpstarter/instances", "aarch64-pool-x7k2p"),
		"exec /usr/bin/systemctl --user daemon-reload",
	}, "\n") + "\n"
	if got := f.host.transcript(); got != want {
		t.Errorf("teardown\n got %q\nwant %q", got, want)
	}
}

func TestSystemdTeardown_ignoresTamperedAnnotations(t *testing.T) {
	host := newRecordingHost()
	(&Provisioner{}).teardownNative(context.Background(), host, DeploymentSystemd, "aarch64-pool-x7k2p",
		"sshd.service", "/home/jumpstarter")
	if len(host.ops) != 0 {
		t.Fatalf("acted on annotations naming something else: %v", host.ops)
	}
}

func TestSystemdEnrichment(t *testing.T) {
	_, es, params, _, exporter := sshGoldenFixture(t)
	params["deployment"] = DeploymentSystemd
	params["systemd"] = systemdParams()
	exporter.Annotations = map[string]string{AnnotationSlot: "1"}
	drivers, err := (&Provisioner{}).EnrichExporterExport(context.Background(), nil,
		es.Spec.Template.Spec.Drivers, params, exporter)
	if err != nil {
		t.Fatal(err)
	}
	var q map[string]any
	_ = json.Unmarshal(drivers[0].Config.Raw, &q)
	if _, ok := q["launcher_socket"]; ok {
		t.Error("systemd instance must launch QEMU itself")
	}
	if port := q["hostfwd"].(map[string]any)["ssh"].(map[string]any)["hostport"]; port != "${port:ssh}" {
		t.Errorf("hostfwd port %v, want the ${port:ssh} placeholder until placed", port)
	}
}
