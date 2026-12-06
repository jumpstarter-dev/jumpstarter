package v1alpha1

import (
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestLeaseExpirationTime(t *testing.T) {
	started := time.Date(2026, 1, 1, 10, 0, 0, 0, time.UTC)
	scheduled := started.Add(5 * time.Minute)
	end := started.Add(3 * time.Hour)
	hour := &metav1.Duration{Duration: time.Hour}

	tests := []struct {
		name   string
		lease  Lease
		want   time.Time
		wantOk bool
	}{
		{name: "not started", lease: Lease{Spec: LeaseSpec{Duration: hour}}},
		{
			name:   "an explicit end time wins",
			lease:  Lease{Spec: LeaseSpec{Duration: hour, EndTime: &metav1.Time{Time: end}}, Status: LeaseStatus{BeginTime: &metav1.Time{Time: started}}},
			want:   end,
			wantOk: true,
		},
		{
			name:   "a scheduled lease runs from its spec begin time",
			lease:  Lease{Spec: LeaseSpec{Duration: hour, BeginTime: &metav1.Time{Time: scheduled}}, Status: LeaseStatus{BeginTime: &metav1.Time{Time: started}}},
			want:   scheduled.Add(time.Hour),
			wantOk: true,
		},
		{
			name:   "an immediate lease runs from when it started",
			lease:  Lease{Spec: LeaseSpec{Duration: hour}, Status: LeaseStatus{BeginTime: &metav1.Time{Time: started}}},
			want:   started.Add(time.Hour),
			wantOk: true,
		},
		{name: "nothing to compute it from", lease: Lease{Status: LeaseStatus{BeginTime: &metav1.Time{Time: started}}}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, ok := tt.lease.ExpirationTime()
			if ok != tt.wantOk || !got.Equal(tt.want) {
				t.Fatalf("ExpirationTime() = %v, %v; want %v, %v", got, ok, tt.want, tt.wantOk)
			}
		})
	}
}

func TestMaximumDurationExceeded(t *testing.T) {
	exporter := &Exporter{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"board": "rpi4"}}}
	qa := &Client{ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"team": "qa"}}}
	from := func(team string) []From {
		return []From{{ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"team": team}}}}
	}
	policy := func(selector string, policies ...Policy) ExporterAccessPolicy {
		return ExporterAccessPolicy{Spec: ExporterAccessPolicySpec{
			ExporterSelector: metav1.LabelSelector{MatchLabels: map[string]string{"board": selector}},
			Policies:         policies,
		}}
	}
	capped := func(team string, d time.Duration) Policy {
		return Policy{From: from(team), MaximumDuration: &metav1.Duration{Duration: d}}
	}

	tests := []struct {
		name      string
		policies  []ExporterAccessPolicy
		spot      bool
		duration  time.Duration
		exceeded  bool
		wantLimit time.Duration
	}{
		{name: "within the maximum", policies: []ExporterAccessPolicy{policy("rpi4", capped("qa", time.Hour))}, duration: time.Hour},
		{name: "past the maximum", policies: []ExporterAccessPolicy{policy("rpi4", capped("qa", time.Hour))}, duration: 2 * time.Hour, exceeded: true, wantLimit: time.Hour},
		{name: "a policy without a maximum", policies: []ExporterAccessPolicy{policy("rpi4", Policy{From: from("qa")})}, duration: 100 * time.Hour},
		{
			name: "one matching policy with room is enough",
			policies: []ExporterAccessPolicy{
				policy("rpi4", capped("qa", time.Hour), capped("qa", 10*time.Hour)),
			},
			duration: 5 * time.Hour,
		},
		{
			name: "the longest maximum is reported when every match is exceeded",
			policies: []ExporterAccessPolicy{
				policy("rpi4", capped("qa", time.Hour), capped("qa", 2*time.Hour)),
			},
			duration: 5 * time.Hour, exceeded: true, wantLimit: 2 * time.Hour,
		},
		{
			name: "a spot policy does not extend a regular lease",
			policies: []ExporterAccessPolicy{
				policy("rpi4", capped("qa", time.Hour), Policy{From: from("qa"), SpotAccess: true, MaximumDuration: &metav1.Duration{Duration: 12 * time.Hour}}),
			},
			duration: 2 * time.Hour, exceeded: true, wantLimit: time.Hour,
		},
		{
			name: "a spot lease follows the spot policy",
			policies: []ExporterAccessPolicy{
				policy("rpi4", capped("qa", time.Hour), Policy{From: from("qa"), SpotAccess: true, MaximumDuration: &metav1.Duration{Duration: 12 * time.Hour}}),
			},
			spot: true, duration: 2 * time.Hour,
		},
		{name: "a policy for another client is ignored", policies: []ExporterAccessPolicy{policy("rpi4", capped("ci", time.Minute))}, duration: time.Hour},
		{name: "a policy for another exporter is ignored", policies: []ExporterAccessPolicy{policy("pi5", capped("qa", time.Minute))}, duration: time.Hour},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			exceeded, limit, err := MaximumDurationExceeded(tt.policies, exporter, qa, tt.spot, tt.duration)
			if err != nil {
				t.Fatal(err)
			}
			if exceeded != tt.exceeded || limit != tt.wantLimit {
				t.Fatalf("MaximumDurationExceeded() = %v, %v; want %v, %v", exceeded, limit, tt.exceeded, tt.wantLimit)
			}
		})
	}
}
