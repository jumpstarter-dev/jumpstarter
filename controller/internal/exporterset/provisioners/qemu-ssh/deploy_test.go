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
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset"
	"github.com/pkg/sftp"
)

// fakeRemoteHost is a RemoteHost whose operations all succeed unless runErr or
// fileErr is set. removeErr overrides RemoveFile for specific paths. It records
// the commands it was asked to run.
type fakeRemoteHost struct {
	runErr      error
	fileErr     error
	removeErr   map[string]error
	runCommands []string
}

func (f *fakeRemoteHost) RunCommand(_ context.Context, cmd string) (CommandResult, error) {
	f.runCommands = append(f.runCommands, cmd)
	return CommandResult{}, f.runErr
}

func (f *fakeRemoteHost) ReconcileFile(context.Context, string, string) (bool, string, error) {
	return false, "", f.fileErr
}

func (f *fakeRemoteHost) RemoveFile(_ context.Context, path string) error {
	if err, ok := f.removeErr[path]; ok {
		return err
	}
	return f.fileErr
}

func (f *fakeRemoteHost) MkdirAll(context.Context, string) error { return f.fileErr }

func (f *fakeRemoteHost) Close() error { return nil }

// deployFixture builds a provisioner over a fake client holding the exporter and
// the SSH-key Secret named by vtc, plus the ExporterSet/VTC/parameters to deploy.
// The exporter's credential Secret is intentionally absent so deployInstance
// fails after recording, letting a test assert what happened before that point.
func deployFixture(t *testing.T, exporter *jumpstarterdevv1alpha1.Exporter) (*Provisioner, client.Client, *virtualtargetv1alpha1.VirtualTargetClass, *virtualtargetv1alpha1.ExporterSet, map[string]any) {
	t.Helper()

	scheme := runtime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := virtualtargetv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}

	exporter.Status.Credential = &corev1.LocalObjectReference{Name: "absent-credential"}

	objs := []client.Object{
		exporter,
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "ssh-key", Namespace: "ns"},
			Data:       map[string][]byte{sshPrivateKeyField: []byte("key")},
		},
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "recorded-secret", Namespace: "ns"},
			Data:       map[string][]byte{sshPrivateKeyField: []byte("key")},
		},
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()

	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "vtc", Namespace: "ns"},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			CredentialsSecretRef: &corev1.LocalObjectReference{Name: "ssh-key"},
		},
	}
	es := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "es", Namespace: "ns"},
	}
	params := map[string]any{"host": map[string]any{"name": "param-host.example.com"}}

	return New("v1.0.0", c), c, vtc, es, params
}

// When a record already exists, Deploy must reconnect to the recorded host, not
// the (possibly changed) parameters, so Cleanup stays consistent with what is
// recorded.
func TestDeploy_reusesRecordedConnection(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "exp",
			Namespace: "ns",
			Annotations: map[string]string{
				AnnotationRemote: `{"host":"recorded-host","port":2222,"user":"deploy-user","secret":"recorded-secret"}`,
			},
		},
	}
	p, _, vtc, es, params := deployFixture(t, exporter)

	var dialed []ConnectionConfig
	p.dialer = func(cfg ConnectionConfig, _ []byte) (RemoteHost, error) {
		dialed = append(dialed, cfg)
		return &fakeRemoteHost{}, nil
	}

	// deployInstance fails on the absent credential Secret; we only care that the
	// dial happened first, to the recorded connection.
	_ = p.Deploy(context.Background(), es, vtc, params, nil, exporter, "")

	if len(dialed) != 1 {
		t.Fatalf("dialer called %d times, want once", len(dialed))
	}
	got := dialed[0]
	if got.Host != "recorded-host" || got.Port != 2222 || got.User != "deploy-user" || got.Secret != "recorded-secret" {
		t.Errorf("dialed %+v, want the recorded connection, not the parameters", got)
	}
}

// A failed dial must not leave a record: nothing was deployed, so Cleanup should
// have nothing to reach and no false orphan warning.
func TestDeploy_doesNotRecordWhenConnectFails(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "exp", Namespace: "ns"},
	}
	p, c, vtc, es, params := deployFixture(t, exporter)
	p.dialer = func(ConnectionConfig, []byte) (RemoteHost, error) {
		return nil, errors.New("dial refused")
	}

	if err := p.Deploy(context.Background(), es, vtc, params, nil, exporter, ""); err == nil {
		t.Fatal("Deploy should surface the dial error")
	}

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(exporter), &got); err != nil {
		t.Fatal(err)
	}
	if _, ok := got.Annotations[AnnotationRemote]; ok {
		t.Error("no record should be written when the dial fails")
	}
}

// The connection must be recorded before deployInstance runs, so a partial
// deploy (deployInstance failing) still leaves a record Cleanup can use.
func TestDeploy_recordsBeforeDeployInstance(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "exp", Namespace: "ns"},
	}
	p, c, vtc, es, params := deployFixture(t, exporter)
	p.dialer = func(ConnectionConfig, []byte) (RemoteHost, error) {
		return &fakeRemoteHost{}, nil
	}

	// deployInstance fails on the absent credential Secret.
	_ = p.Deploy(context.Background(), es, vtc, params, nil, exporter, "")

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(exporter), &got); err != nil {
		t.Fatal(err)
	}
	rec, present, err := recordFromExporter(&got)
	if err != nil || !present {
		t.Fatalf("record should be written before deployInstance: present=%v err=%v", present, err)
	}
	if rec.Host != "param-host.example.com" {
		t.Errorf("recorded host = %q, want param-host.example.com", rec.Host)
	}
	if !rec.DeployedAt.IsZero() {
		t.Error("DeployedAt should be zero for a failed partial deploy")
	}
}

// A broken transport during teardown must be returned so Cleanup retries instead
// of deleting the record and leaving the resources stranded without a warning.
func TestTeardownInstance_returnsTransportError(t *testing.T) {
	p := New("v1.0.0", nil)
	host := &fakeRemoteHost{runErr: errors.New("connection reset")}
	if _, err := p.teardownInstance(context.Background(), host, "exp"); err == nil {
		t.Fatal("teardownInstance should return a transport error")
	}
	// The connection is broken, so nothing after the first failed step can run.
	if len(host.runCommands) != 1 {
		t.Errorf("ran %d commands after a transport error, want 1", len(host.runCommands))
	}
}

func TestTeardownInstance_succeeds(t *testing.T) {
	p := New("v1.0.0", nil)
	leftover, err := p.teardownInstance(context.Background(), &fakeRemoteHost{}, "exp")
	if err != nil || len(leftover) != 0 {
		t.Fatalf("teardownInstance() = %v, %v; want no leftovers and nil", leftover, err)
	}
}

// permissionDenied is what the SFTP server sends back when it refuses a remove.
func permissionDenied() error {
	return &sftp.StatusError{Code: uint32(sftp.ErrSSHFxPermissionDenied)}
}

// A file the host refuses to remove is a host-side problem on a working
// connection: teardown must finish the remaining steps and report the file,
// not return an error that would hold the finalizer forever.
func TestTeardownInstance_reportsHostSideFileErrors(t *testing.T) {
	p := New("v1.0.0", nil)
	blocked := QuadletDir + "/" + ExporterContainerFileName("exp")
	host := &fakeRemoteHost{removeErr: map[string]error{blocked: permissionDenied()}}

	leftover, err := p.teardownInstance(context.Background(), host, "exp")
	if err != nil {
		t.Fatalf("teardownInstance() err = %v, want nil for a host-side failure", err)
	}
	if len(leftover) != 1 || leftover[0] != blocked {
		t.Errorf("leftover = %v, want [%s]", leftover, blocked)
	}
	// stop, daemon-reload, podman rm, podman volume rm all still ran.
	if len(host.runCommands) != 4 {
		t.Errorf("ran %d commands, want 4 (teardown must continue)", len(host.runCommands))
	}
}

// A RemoveFile error that is not an SFTP status (connection lost) is transport:
// it must be returned so Cleanup retries.
func TestTeardownInstance_returnsTransportFileError(t *testing.T) {
	p := New("v1.0.0", nil)
	host := &fakeRemoteHost{fileErr: sftp.ErrSSHFxConnectionLost}
	if _, err := p.teardownInstance(context.Background(), host, "exp"); err == nil {
		t.Fatal("teardownInstance should return a transport RemoveFile error")
	}
}

// End to end through Cleanup: a file the host refuses to remove is reported as
// orphaned (Warning Event, finalizer clears), naming the file.
func TestCleanup_reportsUnremovableFilesAsOrphaned(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "exp",
			Namespace: "ns",
			Annotations: map[string]string{
				AnnotationRemote: `{"host":"recorded-host","port":22,"user":"root","secret":"recorded-secret"}`,
			},
		},
	}
	p, _, _, es, _ := deployFixture(t, exporter)
	blocked := ExporterConfigDir + "/exp.yaml"
	p.dialer = func(ConnectionConfig, []byte) (RemoteHost, error) {
		return &fakeRemoteHost{removeErr: map[string]error{blocked: permissionDenied()}}, nil
	}

	err := p.Cleanup(context.Background(), es, exporter)
	var orphaned *exporterset.OrphanedResourcesError
	if !errors.As(err, &orphaned) {
		t.Fatalf("Cleanup() = %v, want OrphanedResourcesError", err)
	}
	if !strings.Contains(orphaned.Message, blocked) || !strings.Contains(orphaned.Message, "recorded-host") {
		t.Errorf("message = %q, want it to name %s and the host", orphaned.Message, blocked)
	}
}

// A corrupt record may not name a host; the warning must still read sensibly.
func TestOrphanedResources_unknownHost(t *testing.T) {
	err := orphanedResources("exp", "", "corrupt")
	if !strings.Contains(err.Error(), "on host <unknown>") {
		t.Errorf("message = %q, want it to say the host is unknown", err.Error())
	}
}
