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
	"errors"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	sigsyaml "sigs.k8s.io/yaml"
)

// multiNICTemplate is a guest with several host forwards, a TCP serial port,
// a program that derives ports from a base, a second NIC on a multicast
// segment, and a side driver the guest reaches through guestfwd.
const multiNICTemplate = `
- name: qemu
  type: jumpstarter_driver_qemu.driver.Qemu
  config:
    arch: aarch64
    hostfwd:
      ssh:        {hostaddr: 127.0.0.1, hostport: "${port:ssh}", guestport: 22}
      automation: {hostaddr: 127.0.0.1, hostport: "${port:automation}", guestport: 8080}
      logs:       {hostaddr: 127.0.0.1, hostport: "${port:logs}", guestport: 3490}
    serial_ports:
      gnss: {listen: "127.0.0.1:${port:gnss}"}
    backends:
      - {kind: netdev, type: socket, id: lan, mcast: "${mcast:lan}"}
      - {kind: chardev, type: socket, id: radio, path: "${socket:radio.sock}", server: "on", wait: "off"}
    devices:
      - {driver: virtio-net-pci, netdev: lan, mac: "${mac:lan}"}
    extra_args: ["-netdev", "user,id=sims,guestfwd=tcp:10.0.2.100:5000-tcp:127.0.0.1:${port:sim}"]
- name: radio-controller
  type: example_driver_radio.driver.Controller
  config: {port: "${port:radio:10}", link_port: "${port:radio_link}"}
- name: sim
  type: jumpstarter_driver_network.driver.TcpNetwork
  config: {host: 127.0.0.1, port: "${port:sim}"}
- name: segment-peer
  type: example_driver_segment.driver.Peer
  config: {group: "${mcast_addr:lan}", port: "${mcast_port:lan}"}
`

func multiNICDrivers(t *testing.T) []virtualtargetv1alpha1.DriverConfig {
	t.Helper()
	var raw []map[string]any
	if err := sigsyaml.Unmarshal([]byte(multiNICTemplate), &raw); err != nil {
		t.Fatal(err)
	}
	var out []virtualtargetv1alpha1.DriverConfig
	for _, d := range raw {
		cfg, err := sigsyaml.Marshal(d["config"])
		if err != nil {
			t.Fatal(err)
		}
		js, err := sigsyaml.YAMLToJSON(cfg)
		if err != nil {
			t.Fatal(err)
		}
		out = append(out, virtualtargetv1alpha1.DriverConfig{
			Name: d["name"].(string), Type: d["type"].(string), Config: &apiextensionsv1.JSON{Raw: js},
		})
	}
	return out
}

func macAgent(a *jumpstarterdevv1alpha1.HostAgent) {
	a.Status.OS = "macos"
	a.Status.BaseDir = "/Users/jumpstarter/instances"
	a.Status.UID = new(int64(501))
}

// exporterConfigOf returns the exporter.yaml the host received for name.
func exporterConfigOf(t *testing.T, f *agentDeployFixture, name string) map[string]any {
	t.Helper()
	raw, ok := f.host.files["/Users/jumpstarter/instances/"+name+"/exporter.yaml"]
	if !ok {
		t.Fatalf("no exporter.yaml for %s; files: %v", name, f.host.files)
	}
	var cfg map[string]any
	if err := sigsyaml.Unmarshal([]byte(raw), &cfg); err != nil {
		t.Fatal(err)
	}
	return cfg["export"].(map[string]any)
}

func TestPlaceholders_twoInstancesOnOneHost(t *testing.T) {
	second := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool-b2c3d", Namespace: "lab"},
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			Endpoint:   "grpc.jumpstarter.example.com:443",
			Credential: &corev1.LocalObjectReference{Name: "aarch64-pool-b2c3d-exporter"},
		},
	}
	f := newAgentDeployFixture(t, macAgent, second, &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool-b2c3d-exporter", Namespace: "lab"},
		Data:       map[string][]byte{"token": []byte("second-token")},
	})
	f.params["deployment"] = DeploymentLaunchd
	f.params["launchd"] = launchdParams()
	f.es.Spec.Template.Spec.Drivers = multiNICDrivers(t)

	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	f.exporter = second
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	if got := f.stored(t).Annotations[AnnotationSlot]; got != "1" {
		t.Fatalf("second instance slot %q, want 1", got)
	}

	a := exporterConfigOf(t, f, "aarch64-pool-x7k2p")
	b := exporterConfigOf(t, f, "aarch64-pool-b2c3d")
	out, err := sigsyaml.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	assertGolden(t, "placeholders_slot1_export.golden", string(out))

	// Every host-side value differs between the two instances.
	values := func(export map[string]any) map[string]bool {
		set := map[string]bool{}
		var walk func(path string, v any)
		walk = func(path string, v any) {
			switch t := v.(type) {
			case map[string]any:
				for k, e := range t {
					walk(path+"."+k, e)
				}
			case []any:
				for _, e := range t {
					walk(path, e)
				}
			default:
				s := strings.TrimSpace(strings.Trim(sigsyamlString(v), "\n"))
				if strings.Contains(path, "port") || strings.Contains(path, "mcast") || strings.Contains(path, "mac") ||
					strings.Contains(path, "listen") || strings.Contains(path, "group") || strings.Contains(path, "path") ||
					strings.Contains(s, "guestfwd") {
					set[s] = true
				}
			}
		}
		walk("", export)
		return set
	}
	va, vb := values(a), values(b)
	for _, guest := range []string{"22", "8080", "3490"} {
		delete(va, guest)
		delete(vb, guest)
	}
	for v := range va {
		if vb[v] {
			t.Errorf("both instances got %s", v)
		}
	}
	if len(va) < 12 {
		t.Errorf("expected many host-side values, found %d: %v", len(va), va)
	}
}

func sigsyamlString(v any) string {
	out, _ := sigsyaml.Marshal(v)
	return string(out)
}

func TestPlaceholders_nativeRefusesFixedHostPorts(t *testing.T) {
	f := newLaunchdFixture(t, nil)
	f.es.Spec.Template.Spec.Drivers = []virtualtargetv1alpha1.DriverConfig{{
		Name: "qemu", Type: qemuDriverType,
		Config: &apiextensionsv1.JSON{Raw: []byte(`{"hostfwd":{"logs":{"hostport":3490,"guestport":3490}}}`)},
	}}
	err := f.deploy()
	if err == nil || !strings.Contains(err.Error(), "fixed host port") {
		t.Fatalf("err = %v", err)
	}
	if len(f.host.ops) != 0 && strings.HasPrefix(f.host.ops[len(f.host.ops)-1], "exec") {
		t.Fatal("started an instance with a fixed host port")
	}

	// The escape hatch, for hosts that run one instance at a time.
	f2 := newLaunchdFixture(t, nil)
	f2.es.Spec.Template.Spec.Drivers = f.es.Spec.Template.Spec.Drivers
	f2.params["allowFixedHostPorts"] = true
	if err := f2.deploy(); err != nil {
		t.Fatalf("allowFixedHostPorts: %v", err)
	}
}

func TestPlaceholders_orphanRemovedBeforePlacement(t *testing.T) {
	f := newLaunchdFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Status.Instances = []string{"aarch64-pool-x7k2p", "gone-abc12"}
	})
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	want := []string{
		"exec /bin/launchctl bootout user/501/dev.jumpstarter.gone-abc12",
		"exec /bin/launchctl bootout gui/501/dev.jumpstarter.gone-abc12",
		"remove-all /Users/jumpstarter/instances/gone-abc12",
		"remove-all " + runtimeDirFor("/Users/jumpstarter/instances", "gone-abc12"),
	}
	if len(f.host.ops) < len(want) {
		t.Fatalf("ops %v", f.host.ops)
	}
	for i, w := range want {
		if f.host.ops[i] != w {
			t.Errorf("op %d = %q, want %q", i, f.host.ops[i], w)
		}
	}
	for _, op := range f.host.ops {
		if strings.Contains(op, "aarch64-pool-x7k2p") && strings.Contains(op, "remove-all") {
			t.Errorf("removed the exporter's own instance: %s", op)
		}
	}
}

func TestPlaceholders_orphanThatCannotBeRemovedBlocksPlacement(t *testing.T) {
	f := newLaunchdFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Status.Instances = []string{"gone-abc12"}
	})
	f.host.removeAllErr = func(string) error { return errors.New("session ended") }
	err := f.deploy()
	if !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
	if _, ok := f.stored(t).Annotations[AnnotationSlot]; ok {
		t.Error("placed an instance while an orphan still holds the host")
	}
}

func TestPlaceholders_configSecretResolvesOncePlaced(t *testing.T) {
	f := newLaunchdFixture(t, nil)
	f.es.Spec.Template.Spec.Drivers = multiNICDrivers(t)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	drivers, err := f.p.EnrichExporterExport(context.Background(), f.vtc,
		f.es.Spec.Template.Spec.Drivers, f.params, f.stored(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, d := range drivers {
		if d.Config != nil && strings.Contains(string(d.Config.Raw), "${") {
			t.Errorf("driver %s still has placeholders: %s", d.Name, d.Config.Raw)
		}
	}
}
