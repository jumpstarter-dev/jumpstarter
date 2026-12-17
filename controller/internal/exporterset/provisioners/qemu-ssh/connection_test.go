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
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func exporterWithAnnotations(ann map[string]string) *jumpstarterdevv1alpha1.Exporter {
	return &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exp", Annotations: ann},
	}
}

func TestRecordFromExporter_partial(t *testing.T) {
	exp := exporterWithAnnotations(map[string]string{
		AnnotationRemote: `{"host":"lab-1","port":2222,"user":"deploy","secret":"ssh-key"}`,
	})
	rec, present, err := recordFromExporter(exp)
	if err != nil {
		t.Fatalf("recordFromExporter() err = %v", err)
	}
	if !present {
		t.Fatal("present should be true for a recorded connection")
	}
	want := ConnectionConfig{Host: "lab-1", Port: 2222, User: "deploy", Secret: "ssh-key"}
	if rec.ConnectionConfig != want {
		t.Errorf("connection = %+v, want %+v", rec.ConnectionConfig, want)
	}
	if !rec.DeployedAt.IsZero() {
		t.Errorf("DeployedAt = %v, want zero for a partial record", rec.DeployedAt)
	}
}

func TestRecordFromExporter_deployed(t *testing.T) {
	when := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	exp := exporterWithAnnotations(map[string]string{
		AnnotationRemote: `{"host":"lab-1","port":2222,"user":"deploy","secret":"ssh-key","deployedAt":"` +
			when.Format(time.RFC3339) + `"}`,
	})
	rec, present, err := recordFromExporter(exp)
	if err != nil || !present {
		t.Fatalf("recordFromExporter() = present=%v err=%v", present, err)
	}
	if !rec.DeployedAt.Equal(when) {
		t.Errorf("DeployedAt = %v, want %v", rec.DeployedAt, when)
	}
}

func TestRecordFromExporter_absent(t *testing.T) {
	for _, ann := range []map[string]string{nil, {}} {
		_, present, err := recordFromExporter(exporterWithAnnotations(ann))
		if present || err != nil {
			t.Errorf("recordFromExporter(%v) = present=%v err=%v, want false, nil", ann, present, err)
		}
	}
}

// A malformed or incomplete record is distinguished from an absent one: present
// is true (resources may exist) and err is non-nil, so the caller can warn about
// orphans rather than silently skipping.
func TestRecordFromExporter_corrupt(t *testing.T) {
	for _, raw := range []string{
		"{not-json",
		`{"host":"","port":22,"user":"root","secret":"s"}`,
		`{"host":"h","port":0,"user":"root","secret":"s"}`,
		`{"host":"h","port":22,"user":"","secret":"s"}`,
		`{"host":"h","port":22,"user":"root","secret":""}`,
	} {
		_, present, err := recordFromExporter(exporterWithAnnotations(map[string]string{AnnotationRemote: raw}))
		if !present {
			t.Errorf("recordFromExporter(%q) present = false, want true (annotation exists)", raw)
		}
		if err == nil {
			t.Errorf("recordFromExporter(%q) err = nil, want an error for a corrupt/incomplete record", raw)
		}
	}
}
