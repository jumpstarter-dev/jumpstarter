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
	"errors"
	"strconv"
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func agentWithCapacity(instances *int32, memory string) *jumpstarterdevv1alpha1.HostAgent {
	a := &jumpstarterdevv1alpha1.HostAgent{ObjectMeta: metav1.ObjectMeta{Name: "mac-lab-07", Namespace: "lab"}}
	if instances != nil || memory != "" {
		a.Spec.Capacity = &jumpstarterdevv1alpha1.HostAgentCapacity{Instances: instances}
		if memory != "" {
			q := resource.MustParse(memory)
			a.Spec.Capacity.Memory = &q
		}
	}
	return a
}

func placed(name string, slot int, memory int64) jumpstarterdevv1alpha1.Exporter {
	return jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{
		Name: name, Namespace: "lab",
		Annotations: map[string]string{
			AnnotationSlot:   strconv.Itoa(slot),
			AnnotationMemory: strconv.FormatInt(memory, 10),
		},
	}}
}

// newcomer is an exporter not yet placed anywhere.
func newcomer() *jumpstarterdevv1alpha1.Exporter {
	return &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{Name: "c", Namespace: "lab"}}
}

func TestPlanPlacement_lowestFreeSlot(t *testing.T) {
	others := []jumpstarterdevv1alpha1.Exporter{placed("a", 0, 0), placed("b", 2, 0)}
	pl, err := planPlacement(agentWithCapacity(nil, ""), newcomer(), others, 8<<30)
	if err != nil {
		t.Fatal(err)
	}
	if pl.Slot != 1 || pl.MemoryBytes != 8<<30 {
		t.Fatalf("placement %+v, want slot 1", pl)
	}
}

func TestPlanPlacement_retryKeepsItsSlot(t *testing.T) {
	self := placed("c", 5, 0)
	others := []jumpstarterdevv1alpha1.Exporter{placed("a", 0, 0), self}
	pl, err := planPlacement(agentWithCapacity(new(int32(2)), ""), &self, others, 0)
	if err != nil {
		t.Fatal(err)
	}
	if pl.Slot != 5 {
		t.Fatalf("slot %d, want the one already recorded", pl.Slot)
	}
}

func TestPlanPlacement_instanceLimit(t *testing.T) {
	others := []jumpstarterdevv1alpha1.Exporter{placed("a", 0, 0), placed("b", 1, 0)}
	_, err := planPlacement(agentWithCapacity(new(int32(2)), ""), newcomer(), others, 0)
	if !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
	if _, err := planPlacement(agentWithCapacity(new(int32(3)), ""), newcomer(), others, 0); err != nil {
		t.Fatalf("room for a third: %v", err)
	}
}

func TestPlanPlacement_memoryLimit(t *testing.T) {
	others := []jumpstarterdevv1alpha1.Exporter{placed("a", 0, 48<<30), placed("b", 1, 40<<30)}
	agent := agentWithCapacity(nil, "96Gi")
	if _, err := planPlacement(agent, newcomer(), others, 8<<30); err != nil {
		t.Fatalf("exactly full should fit: %v", err)
	}
	if _, err := planPlacement(agent, newcomer(), others, 9<<30); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("err = %v, want ErrHostUnavailable", err)
	}
}

func TestCheckAgentHealthy(t *testing.T) {
	now := time.Now()
	agent := agentWithCapacity(nil, "")
	if err := checkAgentHealthy(agent, now); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("disconnected agent: %v", err)
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type: string(jumpstarterdevv1alpha1.HostAgentConditionTypeConnected), Status: metav1.ConditionTrue, Reason: "Listening",
	})
	agent.Status.LastSeen = &metav1.Time{Time: now.Add(-2 * time.Minute)}
	if err := checkAgentHealthy(agent, now); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("stale agent: %v", err)
	}
	agent.Status.LastSeen = &metav1.Time{Time: now.Add(-20 * time.Second)}
	if err := checkAgentHealthy(agent, now); err != nil {
		t.Fatalf("healthy agent: %v", err)
	}
}

func TestRequestedMemoryBytes(t *testing.T) {
	for _, tc := range []struct {
		in   any
		want int64
	}{
		{nil, 0},
		{"8Gi", 8 << 30},
		{"512Mi", 512 << 20},
		{float64(2048), 2048 << 20},
	} {
		params := map[string]any{}
		if tc.in != nil {
			params["resources"] = map[string]any{"memory": tc.in}
		}
		got, err := requestedMemoryBytes(params)
		if err != nil || got != tc.want {
			t.Errorf("%v: got %d, %v; want %d", tc.in, got, err, tc.want)
		}
	}
	if _, err := requestedMemoryBytes(map[string]any{"resources": map[string]any{"memory": "lots"}}); err == nil {
		t.Error("bad quantity accepted")
	}
}

func TestParseDeployment(t *testing.T) {
	if d, err := ParseDeployment(map[string]any{}); err != nil || d != DeploymentQuadlet {
		t.Fatalf("default = %q, %v", d, err)
	}
	if _, err := ParseDeployment(map[string]any{"deployment": "chroot"}); err == nil {
		t.Error("unknown deployment accepted")
	}
}
