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
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/provisioners/kubevirt"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/clientcmd"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"
	kubevirtv1 "kubevirt.io/api/core/v1"
)

func TestKubeVirtRemoteSchedulingCondition(t *testing.T) {
	const schedulerMessage = "0/2 nodes are available: 2 node(s) didn't match Pod's node affinity/selector."
	const groupVersion = "kubevirt.io/v1"
	version := metav1.GroupVersionForDiscovery{GroupVersion: groupVersion, Version: "v1"}
	group := metav1.APIGroup{Name: "kubevirt.io", Versions: []metav1.GroupVersionForDiscovery{version}, PreferredVersion: version}

	type remoteResponse struct {
		condition *kubevirtv1.VirtualMachineInstanceCondition
		status    int
		reason    metav1.StatusReason
	}
	var remote atomic.Pointer[remoteResponse]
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
		case "/apis/kubevirt.io/v1/namespaces/guests/virtualmachineinstances/exp-1":
			response := remote.Load()
			if response.status != 0 {
				w.WriteHeader(response.status)
				payload = metav1.Status{
					TypeMeta: metav1.TypeMeta{Kind: "Status", APIVersion: "v1"},
					Status:   metav1.StatusFailure, Reason: response.reason, Code: int32(response.status),
				}
				break
			}
			payload = kubevirtv1.VirtualMachineInstance{
				TypeMeta:   metav1.TypeMeta{Kind: "VirtualMachineInstance", APIVersion: groupVersion},
				ObjectMeta: metav1.ObjectMeta{Name: "exp-1", Namespace: "guests"},
				Spec:       kubevirtv1.VirtualMachineInstanceSpec{Architecture: "arm64"},
				Status: kubevirtv1.VirtualMachineInstanceStatus{
					Phase: kubevirtv1.Scheduling, Conditions: []kubevirtv1.VirtualMachineInstanceCondition{*response.condition},
				},
			}
		default:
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
	remoteCredentials := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "remote-kubeconfig", Namespace: nsDefault},
		Data:       map[string][]byte{"kubeconfig": kubeconfig},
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
	exporter := makeExporterWithCredential()
	exporter.Status.Conditions[0].Status = metav1.ConditionTrue
	r, c := newReconciler(t, es, vtc, exporter, makePod(exporter.Name, corev1.PodRunning), makeCACM(),
		makeCredentialSecret(exporter.Name), remoteCredentials)
	r.Provisioner = kubevirt.New("dev", c)

	unschedulable := &kubevirtv1.VirtualMachineInstanceCondition{
		Type:   kubevirtv1.VirtualMachineInstanceConditionType(corev1.PodScheduled),
		Status: corev1.ConditionFalse, Reason: corev1.PodReasonUnschedulable, Message: schedulerMessage,
	}
	scheduled := &kubevirtv1.VirtualMachineInstanceCondition{
		Type: kubevirtv1.VirtualMachineInstanceConditionType(corev1.PodScheduled), Status: corev1.ConditionTrue,
	}
	for _, tc := range []struct {
		name     string
		response remoteResponse
		want     metav1.ConditionStatus
	}{
		{name: "halted", response: remoteResponse{status: http.StatusNotFound, reason: metav1.StatusReasonNotFound}, want: metav1.ConditionFalse},
		{name: "unschedulable", response: remoteResponse{condition: unschedulable}, want: metav1.ConditionTrue},
		{name: "status unavailable", response: remoteResponse{status: http.StatusForbidden, reason: metav1.StatusReasonForbidden}, want: metav1.ConditionUnknown},
		{name: "recovers", response: remoteResponse{condition: scheduled}, want: metav1.ConditionFalse},
		{name: "fails again", response: remoteResponse{condition: unschedulable}, want: metav1.ConditionTrue},
		{name: "stops", response: remoteResponse{status: http.StatusNotFound, reason: metav1.StatusReasonNotFound}, want: metav1.ConditionFalse},
	} {
		t.Run(tc.name, func(t *testing.T) {
			remote.Store(&tc.response)
			result := reconcileOnce(t, r)
			updated := getExporterSet(t, c)
			condition := meta.FindStatusCondition(updated.Status.Conditions, "RemoteSchedulingFailed")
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
			if result.RequeueAfter <= 0 {
				t.Fatal("expected a periodic requeue to refresh remote VMI status")
			}
		})
	}
}
