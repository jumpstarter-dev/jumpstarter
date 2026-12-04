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
	"os"
	"path/filepath"
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type agentDeployFixture struct {
	p        *Provisioner
	c        client.Client
	es       *virtualtargetv1alpha1.ExporterSet
	vtc      *virtualtargetv1alpha1.VirtualTargetClass
	params   map[string]any
	images   *virtualtargetv1alpha1.ImageOverrides
	exporter *jumpstarterdevv1alpha1.Exporter
	host     *recordingHost
	dialed   []AgentConnectConfig
}

// newAgentDeployFixture is the SSH golden fixture with transport: agent, a
// connected HostAgent, and connectAgent replaced by a recording host.
func newAgentDeployFixture(t *testing.T, agentMutate func(*jumpstarterdevv1alpha1.HostAgent), extra ...client.Object) *agentDeployFixture {
	t.Helper()
	_, es, params, images, exporter := sshGoldenFixture(t)
	params["host"] = map[string]any{"transport": "agent", "name": "mac-lab-07"}

	agent := &jumpstarterdevv1alpha1.HostAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "mac-lab-07", Namespace: "lab"},
		Status: jumpstarterdevv1alpha1.HostAgentStatus{
			DialCredential: &corev1.LocalObjectReference{Name: "mac-lab-07-hostagent-dial"},
			LastSeen:       &metav1.Time{Time: time.Now()},
		},
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:   string(jumpstarterdevv1alpha1.HostAgentConditionTypeConnected),
		Status: metav1.ConditionTrue, Reason: "Listening",
	})
	if agentMutate != nil {
		agentMutate(agent)
	}
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{ObjectMeta: metav1.ObjectMeta{Name: "qemu-hvf", Namespace: "lab"}}
	es.Spec.VirtualTargetClassName = vtc.Name

	scheme := runtime.NewScheme()
	for _, add := range []func(*runtime.Scheme) error{
		jumpstarterdevv1alpha1.AddToScheme, virtualtargetv1alpha1.AddToScheme, corev1.AddToScheme,
	} {
		if err := add(scheme); err != nil {
			t.Fatal(err)
		}
	}
	objs := append([]client.Object{
		exporter, agent, vtc,
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "aarch64-pool-x7k2p-exporter", Namespace: "lab"},
			Data:       map[string][]byte{"token": []byte("exporter-token")},
		},
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "mac-lab-07-hostagent-dial", Namespace: "lab"},
			Data:       map[string][]byte{"token": []byte("dial-token")},
		},
		&corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Name: defaultCAConfigMap, Namespace: "lab"},
			Data:       map[string]string{defaultCAConfigMapKey: "CA"},
		},
	}, extra...)
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()

	f := &agentDeployFixture{
		p: New("v1.0.0", c), c: c, es: es, vtc: vtc, params: params, images: images,
		exporter: exporter, host: newRecordingHost(),
	}
	orig := connectAgent
	connectAgent = func(cfg AgentConnectConfig) (RemoteHost, error) {
		f.dialed = append(f.dialed, cfg)
		return f.host, nil
	}
	t.Cleanup(func() { connectAgent = orig })
	return f
}

func (f *agentDeployFixture) deploy() error {
	return f.p.Deploy(context.Background(), f.es, f.vtc, f.params, f.images, f.exporter,
		"-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n")
}

func (f *agentDeployFixture) stored(t *testing.T) *jumpstarterdevv1alpha1.Exporter {
	t.Helper()
	var e jumpstarterdevv1alpha1.Exporter
	if err := f.c.Get(context.Background(), client.ObjectKeyFromObject(f.exporter), &e); err != nil {
		t.Fatal(err)
	}
	return &e
}

func TestAgentDeploy_quadletSendsTheSSHSequence(t *testing.T) {
	f := newAgentDeployFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}

	// Same files and commands as over SSH, delivered through the agent.
	want, err := os.ReadFile(filepath.Join("testdata", "ssh_deploy.golden"))
	if err != nil {
		t.Fatal(err)
	}
	if got := f.host.transcript(); got != string(want) {
		t.Errorf("agent quadlet deploy differs from the SSH golden:\n%s", got)
	}

	if len(f.dialed) != 1 {
		t.Fatalf("dialed %d times", len(f.dialed))
	}
	cfg := f.dialed[0]
	if cfg.ControllerEndpoint != "grpc.jumpstarter.example.com:443" || cfg.Namespace != "lab" ||
		cfg.Name != "mac-lab-07" || cfg.DialToken != "dial-token" || cfg.CABundle == "" {
		t.Errorf("connect config %+v", cfg)
	}

	ann := f.stored(t).Annotations
	for k, want := range map[string]string{
		AnnotationHost:      "mac-lab-07",
		AnnotationTransport: TransportAgent,
		AnnotationSlot:      "0",
		AnnotationMemory:    "8589934592",
	} {
		if ann[k] != want {
			t.Errorf("annotation %s = %q, want %q", k, ann[k], want)
		}
	}
	if ann[AnnotationDeployedAt] == "" {
		t.Error("not marked deployed")
	}
	if _, ok := ann[AnnotationCredentialsSecret]; ok {
		t.Error("SSH credentials annotation written for an agent host")
	}
}

func TestAgentDeploy_refusesFullHostBeforeTouchingIt(t *testing.T) {
	other := &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{
		Name: "other-set-abc12", Namespace: "lab",
		Annotations: map[string]string{
			AnnotationHost: "mac-lab-07", AnnotationTransport: TransportAgent, AnnotationSlot: "0",
		},
	}}
	f := newAgentDeployFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Spec.Capacity = &jumpstarterdevv1alpha1.HostAgentCapacity{Instances: new(int32(1))}
	}, other)

	err := f.deploy()
	if !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
	// Connecting is lazy and sends nothing; no operation may reach the host.
	if len(f.host.ops) != 0 {
		t.Fatalf("touched a full host: %v", f.host.ops)
	}
	if _, ok := f.stored(t).Annotations[AnnotationHost]; ok {
		t.Error("recorded an assignment to a full host")
	}
}

func TestAgentDeploy_takesNextSlotAcrossExporterSets(t *testing.T) {
	other := &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{
		Name: "other-set-abc12", Namespace: "lab",
		Annotations: map[string]string{
			AnnotationHost: "mac-lab-07", AnnotationTransport: TransportAgent, AnnotationSlot: "0",
		},
	}}
	f := newAgentDeployFixture(t, nil, other)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	if got := f.stored(t).Annotations[AnnotationSlot]; got != "1" {
		t.Fatalf("slot %q, want 1", got)
	}
}

func TestAgentDeploy_refusesDisconnectedAgent(t *testing.T) {
	f := newAgentDeployFixture(t, func(a *jumpstarterdevv1alpha1.HostAgent) {
		a.Status.Conditions = nil
	})
	if err := f.deploy(); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
	if len(f.host.ops) != 0 {
		t.Fatal("touched a disconnected host")
	}
}

func TestAgentDeploy_needsNoSSHCredentials(t *testing.T) {
	// The VirtualTargetClass has no credentialsSecretRef; SSH would refuse.
	f := newAgentDeployFixture(t, nil)
	if f.vtc.Spec.CredentialsSecretRef != nil {
		t.Fatal("fixture should not carry SSH credentials")
	}
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
}

func TestAgentCleanup_sendsTheSSHTeardown(t *testing.T) {
	f := newAgentDeployFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	f.host.ops = nil

	if err := f.p.Cleanup(context.Background(), f.es, f.stored(t)); err != nil {
		t.Fatal(err)
	}
	want, err := os.ReadFile(filepath.Join("testdata", "ssh_teardown.golden"))
	if err != nil {
		t.Fatal(err)
	}
	if got := f.host.transcript(); got != string(want) {
		t.Errorf("agent teardown differs from the SSH golden:\n%s", got)
	}
	if cfg := f.dialed[len(f.dialed)-1]; cfg.CABundle != "CA" {
		t.Errorf("cleanup CA bundle = %q, want the one from the ConfigMap", cfg.CABundle)
	}
}

func TestAgentCleanup_skipsWhenHostAgentIsGone(t *testing.T) {
	f := newAgentDeployFixture(t, nil)
	if err := f.deploy(); err != nil {
		t.Fatal(err)
	}
	f.host.ops = nil
	if err := f.c.Delete(context.Background(), &jumpstarterdevv1alpha1.HostAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "mac-lab-07", Namespace: "lab"},
	}); err != nil {
		t.Fatal(err)
	}
	if err := f.p.Cleanup(context.Background(), f.es, f.stored(t)); err != nil {
		t.Fatalf("cleanup should not wedge on a deleted HostAgent: %v", err)
	}
	if len(f.host.ops) != 0 {
		t.Fatal("tried to tear down through a deleted HostAgent")
	}
}
