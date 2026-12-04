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
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

var updateGolden = flag.Bool("update", false, "rewrite golden files under testdata/")

// recordingHost is a RemoteHost that records every operation, in order, with
// its full arguments and file contents, and reports every command as
// succeeding.
type recordingHost struct {
	ops   []string
	files map[string]string
	// execResult, when set, scripts Exec's result.
	execResult func(argv []string) CommandResult
	// removeAllErr, when set, scripts RemoveAll's error.
	removeAllErr func(path string) error
}

func newRecordingHost() *recordingHost {
	return &recordingHost{files: map[string]string{}}
}

func (r *recordingHost) RunCommand(_ context.Context, cmd string) (CommandResult, error) {
	r.ops = append(r.ops, "run "+cmd)
	return CommandResult{}, nil
}

func (r *recordingHost) ReconcileFile(_ context.Context, path, content string) (bool, string, error) {
	r.ops = append(r.ops, fmt.Sprintf("reconcile %s\n%s<<EOF", path, content))
	changed := r.files[path] != content
	r.files[path] = content
	return changed, "", nil
}

func (r *recordingHost) RemoveFile(_ context.Context, path string) error {
	r.ops = append(r.ops, "remove "+path)
	delete(r.files, path)
	return nil
}

func (r *recordingHost) Exec(_ context.Context, argv []string) (CommandResult, error) {
	r.ops = append(r.ops, "exec "+strings.Join(argv, " "))
	if r.execResult != nil {
		return r.execResult(argv), nil
	}
	return CommandResult{}, nil
}

func (r *recordingHost) RemoveAll(_ context.Context, path string) error {
	r.ops = append(r.ops, "remove-all "+path)
	if r.removeAllErr != nil {
		if err := r.removeAllErr(path); err != nil {
			return err
		}
	}
	for p := range r.files {
		if p == path || strings.HasPrefix(p, path+"/") {
			delete(r.files, p)
		}
	}
	return nil
}

func (r *recordingHost) MkdirAll(_ context.Context, path string) error {
	r.ops = append(r.ops, "mkdir "+path)
	return nil
}

func (r *recordingHost) Close() error { return nil }

func (r *recordingHost) transcript() string {
	return strings.Join(r.ops, "\n") + "\n"
}

func assertGolden(t *testing.T, name, got string) {
	t.Helper()
	path := filepath.Join("testdata", name)
	if *updateGolden {
		if err := os.MkdirAll("testdata", 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(got), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read golden %s (run with -update to create it): %v", path, err)
	}
	if string(want) != got {
		t.Errorf("%s differs from what the provisioner sent; if intended, rerun with -update.\n--- got ---\n%s", path, got)
	}
}

// sshGoldenFixture is a representative qemu-ssh ExporterSet: KVM, an extra
// device, host networking, a QEMU driver with partial config and image
// overrides.
func sshGoldenFixture(t *testing.T) (*Provisioner, *virtualtargetv1alpha1.ExporterSet, map[string]any,
	*virtualtargetv1alpha1.ImageOverrides, *jumpstarterdevv1alpha1.Exporter) {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool-x7k2p", Namespace: "lab"},
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			Endpoint:   "grpc.jumpstarter.example.com:443",
			Credential: &corev1.LocalObjectReference{Name: "aarch64-pool-x7k2p-exporter"},
		},
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool-x7k2p-exporter", Namespace: "lab"},
		Data:       map[string][]byte{"token": []byte("exporter-token")},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(exporter, secret).Build()

	es := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool", Namespace: "lab"},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			Template: virtualtargetv1alpha1.ExporterSetTemplate{
				Spec: virtualtargetv1alpha1.ExporterTemplateSpec{
					Drivers: []virtualtargetv1alpha1.DriverConfig{{
						Name:   "qemu",
						Type:   qemuDriverType,
						Config: &apiextensionsv1.JSON{Raw: []byte(`{"arch":"aarch64"}`)},
					}},
				},
			},
		},
	}
	params := map[string]any{
		"host":      map[string]any{"name": "lab-host-01.example.com", "user": "core", "port": float64(2200)},
		"resources": map[string]any{"cpu": float64(4), "memory": "8Gi"},
		"storage":   map[string]any{"size": "20Gi"},
		"runtime": map[string]any{
			"kvm":          true,
			"host_network": true,
			"devices":      []any{"/dev/vhost-net"},
		},
	}
	images := &virtualtargetv1alpha1.ImageOverrides{
		Exporter: &virtualtargetv1alpha1.ImageSpec{Image: "quay.io/example/exporter:1.0"},
		Runtime:  &virtualtargetv1alpha1.ImageSpec{Image: "quay.io/example/runtime:1.0"},
	}
	return New("v1.0.0", c), es, params, images, exporter
}

// TestSSHDeployTranscript pins exactly what transport: ssh sends to a host on
// deploy: every directory, file (with contents) and command, in order.
func TestSSHDeployTranscript(t *testing.T) {
	p, es, params, images, exporter := sshGoldenFixture(t)
	host := newRecordingHost()
	if err := p.deployInstance(context.Background(), host, es, params, images, exporter,
		"-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n"); err != nil {
		t.Fatal(err)
	}
	assertGolden(t, "ssh_deploy.golden", host.transcript())
}

// TestSSHTeardownTranscript pins what transport: ssh sends on teardown.
func TestSSHTeardownTranscript(t *testing.T) {
	p, _, _, _, _ := sshGoldenFixture(t)
	host := newRecordingHost()
	p.teardownInstance(context.Background(), host, "aarch64-pool-x7k2p")
	assertGolden(t, "ssh_teardown.golden", host.transcript())
}
