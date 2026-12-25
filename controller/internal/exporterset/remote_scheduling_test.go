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

package exporterset

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/provisioners/kubevirt"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/provisioners/qemu"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/clientcmd"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"
	kubevirtv1 "kubevirt.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

const schedulerMessage = "0/2 nodes are available: 2 node(s) didn't match Pod's node affinity/selector."

// vmiList is what the fake target cluster answers to a VMI List in "guests":
// the items, or an error status when status is set.
type vmiList struct {
	items  []kubevirtv1.VirtualMachineInstance
	status int
	reason metav1.StatusReason
}

// fakeTargetCluster serves just enough of a KubeVirt API server for the
// provisioner's remote client, and counts every request that reads VMIs.
type fakeTargetCluster struct {
	vmis        atomic.Pointer[vmiList]
	vmiRequests atomic.Int32
	kubeconfig  []byte
}

func newFakeTargetCluster(t *testing.T) *fakeTargetCluster {
	t.Helper()
	const groupVersion = "kubevirt.io/v1"
	version := metav1.GroupVersionForDiscovery{GroupVersion: groupVersion, Version: "v1"}
	group := metav1.APIGroup{Name: "kubevirt.io", Versions: []metav1.GroupVersionForDiscovery{version}, PreferredVersion: version}

	target := &fakeTargetCluster{}
	target.vmis.Store(&vmiList{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		var payload any
		switch req.URL.Path {
		case "/api":
			payload = metav1.APIVersions{Versions: []string{"v1"}}
		case "/apis":
			payload = metav1.APIGroupList{Groups: []metav1.APIGroup{group}}
		case "/apis/kubevirt.io":
			payload = group
		case "/apis/kubevirt.io/v1":
			payload = metav1.APIResourceList{GroupVersion: groupVersion, APIResources: []metav1.APIResource{{
				Name: "virtualmachineinstances", Kind: "VirtualMachineInstance", Namespaced: true,
			}}}
		case "/apis/kubevirt.io/v1/namespaces/guests/virtualmachineinstances":
			target.vmiRequests.Add(1)
			response := target.vmis.Load()
			if response.status != 0 {
				w.WriteHeader(response.status)
				payload = metav1.Status{
					TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"},
					Status:   metav1.StatusFailure, Reason: response.reason, Code: int32(response.status),
				}
				break
			}
			payload = kubevirtv1.VirtualMachineInstanceList{
				TypeMeta: metav1.TypeMeta{Kind: "VirtualMachineInstanceList", APIVersion: groupVersion},
				Items:    response.items,
			}
		default:
			// Includes reads of single VMIs, which answer as if the guest were halted.
			if strings.Contains(req.URL.Path, "virtualmachineinstances") {
				target.vmiRequests.Add(1)
			}
			http.NotFound(w, req)
			return
		}
		if err := json.NewEncoder(w).Encode(payload); err != nil {
			t.Errorf("encode %s: %v", req.URL.Path, err)
		}
	}))
	t.Cleanup(server.Close)

	kubeconfig, err := clientcmd.Write(clientcmdapi.Config{
		Clusters:       map[string]*clientcmdapi.Cluster{"remote": {Server: server.URL}},
		Contexts:       map[string]*clientcmdapi.Context{"remote": {Cluster: "remote"}},
		CurrentContext: "remote",
	})
	if err != nil {
		t.Fatal(err)
	}
	target.kubeconfig = kubeconfig
	return target
}

func guestVMI(name string, scheduled corev1.ConditionStatus) kubevirtv1.VirtualMachineInstance {
	condition := kubevirtv1.VirtualMachineInstanceCondition{
		Type:   kubevirtv1.VirtualMachineInstanceConditionType(corev1.PodScheduled),
		Status: scheduled,
	}
	phase := kubevirtv1.Running
	if scheduled == corev1.ConditionFalse {
		condition.Reason = corev1.PodReasonUnschedulable
		condition.Message = schedulerMessage
		phase = kubevirtv1.Scheduling
	}
	return kubevirtv1.VirtualMachineInstance{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "guests"},
		Spec:       kubevirtv1.VirtualMachineInstanceSpec{Architecture: "arm64"},
		Status: kubevirtv1.VirtualMachineInstanceStatus{
			Phase: phase, Conditions: []kubevirtv1.VirtualMachineInstanceCondition{condition},
		},
	}
}

type remoteSchedulingFixture struct {
	scaling  *ExporterSetReconciler
	observer *RemoteSchedulingReconciler
	client   client.Client
	target   *fakeTargetCluster
}

// newRemoteSchedulingFixture builds a kubevirt ExporterSet whose guests run on
// a fake target cluster, plus the given objects.
func newRemoteSchedulingFixture(t *testing.T, objs ...client.Object) remoteSchedulingFixture {
	t.Helper()
	target := newFakeTargetCluster(t)
	remoteCredentials := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "remote-kubeconfig", Namespace: nsDefault},
		Data:       map[string][]byte{"kubeconfig": target.kubeconfig},
	}
	vtc := makeVTC()
	vtc.Spec.Provisioner = kubevirt.ProvisionerName
	vtc.Spec.CredentialsSecretRef = &corev1.LocalObjectReference{Name: remoteCredentials.Name}
	vtc.Spec.Parameters = &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"guests","architecture":"arm64","image":"quay.io/example/autosd:latest"}`)}
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MaxReplicas = 1
		es.Finalizers = []string{finalizerRemoteCleanupPrefix + kubevirt.ProvisionerName}
	})
	scaling, c := newReconciler(t, append([]client.Object{es, vtc, remoteCredentials}, objs...)...)
	provisioner := kubevirt.New("dev", c)
	scaling.Provisioner = provisioner
	return remoteSchedulingFixture{
		scaling:  scaling,
		observer: &RemoteSchedulingReconciler{Client: c, Observer: provisioner},
		client:   c,
		target:   target,
	}
}

func (f remoteSchedulingFixture) observe(t *testing.T) (reconcile.Result, *metav1.Condition) {
	t.Helper()
	result, err := f.observer.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: "demo-set", Namespace: nsDefault},
	})
	if err != nil {
		t.Fatalf("Reconcile() error = %v", err)
	}
	updated := getExporterSet(t, f.client)
	return result, meta.FindStatusCondition(updated.Status.Conditions, "RemoteSchedulingFailed")
}

func TestRemoteSchedulingCondition(t *testing.T) {
	exporter := makeExporterWithCredential()
	exporter.Status.Conditions[0].Status = metav1.ConditionTrue
	f := newRemoteSchedulingFixture(t, exporter, makePod(exporter.Name, corev1.PodRunning), makeCACM(),
		makeCredentialSecret(exporter.Name))

	for _, tc := range []struct {
		name string
		vmis vmiList
		want metav1.ConditionStatus
	}{
		{name: "halted", want: metav1.ConditionFalse},
		{name: "unschedulable", vmis: vmiList{items: []kubevirtv1.VirtualMachineInstance{guestVMI("exp-1", corev1.ConditionFalse)}}, want: metav1.ConditionTrue},
		{name: "status unavailable", vmis: vmiList{status: http.StatusForbidden, reason: metav1.StatusReasonForbidden}, want: metav1.ConditionUnknown},
		{name: "recovers", vmis: vmiList{items: []kubevirtv1.VirtualMachineInstance{guestVMI("exp-1", corev1.ConditionTrue)}}, want: metav1.ConditionFalse},
		{name: "fails again", vmis: vmiList{items: []kubevirtv1.VirtualMachineInstance{guestVMI("exp-1", corev1.ConditionFalse)}}, want: metav1.ConditionTrue},
		{name: "stops", want: metav1.ConditionFalse},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f.target.vmis.Store(&tc.vmis)
			result, condition := f.observe(t)
			if condition == nil || condition.Status != tc.want {
				t.Fatalf("RemoteSchedulingFailed = %#v, want %s", condition, tc.want)
			}
			if tc.want == metav1.ConditionTrue {
				for _, detail := range []string{"guests/exp-1", "arm64", schedulerMessage} {
					if !strings.Contains(condition.Message, detail) {
						t.Errorf("condition message %q is missing %q", condition.Message, detail)
					}
				}
			}
			if result.RequeueAfter != remoteSchedulingPollInterval {
				t.Fatalf("RequeueAfter = %v, want %v to refresh remote VMI status", result.RequeueAfter, remoteSchedulingPollInterval)
			}
		})
	}

	t.Run("unchanged observation writes nothing", func(t *testing.T) {
		before := getExporterSet(t, f.client).ResourceVersion
		f.observe(t)
		if after := getExporterSet(t, f.client).ResourceVersion; after != before {
			t.Fatalf("status written for an unchanged observation: resourceVersion %s -> %s", before, after)
		}
	})

	t.Run("scaling does not wait on the target cluster", func(t *testing.T) {
		before := f.target.vmiRequests.Load()
		reconcileOnce(t, f.scaling)
		if after := f.target.vmiRequests.Load(); after != before {
			t.Fatalf("ExporterSet reconcile read remote VMIs %d times", after-before)
		}
	})

	t.Run("class deleted clears stale condition", func(t *testing.T) {
		f.target.vmis.Store(&vmiList{items: []kubevirtv1.VirtualMachineInstance{guestVMI("exp-1", corev1.ConditionFalse)}})
		if _, condition := f.observe(t); condition == nil || condition.Status != metav1.ConditionTrue {
			t.Fatalf("RemoteSchedulingFailed = %#v, want True before deletion", condition)
		}
		var vtc virtualtargetv1alpha1.VirtualTargetClass
		if err := f.client.Get(context.Background(), types.NamespacedName{Name: "qemu-class", Namespace: nsDefault}, &vtc); err != nil {
			t.Fatal(err)
		}
		if err := f.client.Delete(context.Background(), &vtc); err != nil {
			t.Fatal(err)
		}
		result, condition := f.observe(t)
		if condition != nil {
			t.Fatalf("RemoteSchedulingFailed = %#v, want it removed when class is missing", condition)
		}
		if result.RequeueAfter != 0 {
			t.Fatalf("RequeueAfter = %v, want no polling while class is missing", result.RequeueAfter)
		}
		// Observing again while the class is still absent must not write status.
		before := getExporterSet(t, f.client).ResourceVersion
		if _, condition := f.observe(t); condition != nil {
			t.Fatalf("RemoteSchedulingFailed = %#v, want nil", condition)
		}
		if after := getExporterSet(t, f.client).ResourceVersion; after != before {
			t.Fatalf("status written while condition already absent: resourceVersion %s -> %s", before, after)
		}
		// Recreating the class lets the next reconcile resume observation.
		vtc.ResourceVersion = ""
		if err := f.client.Create(context.Background(), &vtc); err != nil {
			t.Fatal(err)
		}
		result, condition = f.observe(t)
		if condition == nil || condition.Status != metav1.ConditionTrue {
			t.Fatalf("RemoteSchedulingFailed = %#v, want True after class recreated", condition)
		}
		if result.RequeueAfter != remoteSchedulingPollInterval {
			t.Fatalf("RequeueAfter = %v, want %v after class recreated", result.RequeueAfter, remoteSchedulingPollInterval)
		}
	})

	t.Run("class switched to another provisioner", func(t *testing.T) {
		f.target.vmis.Store(&vmiList{items: []kubevirtv1.VirtualMachineInstance{guestVMI("exp-1", corev1.ConditionFalse)}})
		if _, condition := f.observe(t); condition == nil || condition.Status != metav1.ConditionTrue {
			t.Fatalf("RemoteSchedulingFailed = %#v, want True before the switch", condition)
		}
		var vtc virtualtargetv1alpha1.VirtualTargetClass
		if err := f.client.Get(context.Background(), types.NamespacedName{Name: "qemu-class", Namespace: nsDefault}, &vtc); err != nil {
			t.Fatal(err)
		}
		vtc.Spec.Provisioner = qemu.ProvisionerName
		if err := f.client.Update(context.Background(), &vtc); err != nil {
			t.Fatal(err)
		}
		result, condition := f.observe(t)
		if condition != nil {
			t.Fatalf("RemoteSchedulingFailed = %#v, want it removed", condition)
		}
		if result.RequeueAfter != 0 {
			t.Fatalf("RequeueAfter = %v, want no polling for another provisioner's set", result.RequeueAfter)
		}
	})
}

func TestRemoteSchedulingConditionCoversPoolInOneList(t *testing.T) {
	var exporters []client.Object
	for _, name := range []string{"exp-1", "exp-2", "exp-3"} {
		exporters = append(exporters, makeExporter(name, true, false, true))
	}
	f := newRemoteSchedulingFixture(t, exporters...)
	f.target.vmis.Store(&vmiList{items: []kubevirtv1.VirtualMachineInstance{
		guestVMI("another-workload", corev1.ConditionFalse),
		guestVMI("exp-1", corev1.ConditionTrue),
		guestVMI("exp-3", corev1.ConditionFalse),
	}})

	_, condition := f.observe(t)
	if condition == nil || condition.Status != metav1.ConditionTrue || !strings.Contains(condition.Message, "guests/exp-3") {
		t.Fatalf("RemoteSchedulingFailed = %#v, want True for guests/exp-3", condition)
	}
	if requests := f.target.vmiRequests.Load(); requests != 1 {
		t.Fatalf("read remote VMIs %d times, want one List for the pool", requests)
	}
}

func TestRemoteSchedulingConditionIdleSet(t *testing.T) {
	f := newRemoteSchedulingFixture(t)

	result, condition := f.observe(t)
	if condition == nil || condition.Status != metav1.ConditionFalse {
		t.Fatalf("RemoteSchedulingFailed = %#v, want False", condition)
	}
	if result.RequeueAfter != 0 {
		t.Fatalf("RequeueAfter = %v, want no polling without exporters", result.RequeueAfter)
	}
	if requests := f.target.vmiRequests.Load(); requests != 0 {
		t.Fatalf("read remote VMIs %d times for a set without exporters", requests)
	}
}
