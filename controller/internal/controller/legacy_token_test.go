package controller

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	api "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authentication"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/user"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

func TestSigningKeyMigration(t *testing.T) {
	fromSeed := func(seed string) *oidc.Signer {
		t.Helper()
		signer, err := oidc.NewSignerFromSeed([]byte(seed), oidc.InternalIssuer, "jumpstarter")
		if err != nil {
			t.Fatal(err)
		}
		return signer
	}
	updated := fromSeed("migration-test-key")
	rotated := fromSeed("rotated-controller-key")
	ecdsaKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	for migration, issueOldToken := range map[string]func(subject string) (string, error){
		"ES256 upgrade": func(subject string) (string, error) {
			now := time.Now()
			return jwt.NewWithClaims(jwt.SigningMethodES256, jwt.RegisteredClaims{
				Issuer: updated.Issuer(), Audience: []string{updated.Audience()}, Subject: subject,
				IssuedAt: jwt.NewNumericDate(now), ExpiresAt: jwt.NewNumericDate(now.Add(time.Hour)),
			}).SignedString(ecdsaKey)
		},
		"CONTROLLER_KEY rotation": fromSeed("initial-controller-key").Token,
	} {
		for _, kind := range []string{"client", "exporter"} {
			for _, allowed := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/fallback=%t", migration, kind, allowed), func(t *testing.T) {
					ctx := t.Context()
					scheme := runtime.NewScheme()
					if err := errors.Join(corev1.AddToScheme(scheme), api.AddToScheme(scheme)); err != nil {
						t.Fatal(err)
					}
					objectMeta := metav1.ObjectMeta{Name: "device", Namespace: "lab", UID: "uid"}
					var owner client.Object = &api.Client{ObjectMeta: objectMeta}
					if kind == "exporter" {
						owner = &api.Exporter{ObjectMeta: objectMeta}
					}
					oldToken, err := issueOldToken(kind + ":lab:device:uid")
					if err != nil {
						t.Fatal(err)
					}
					secretKey := client.ObjectKey{Name: "device-" + kind, Namespace: "lab"}
					kc := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(owner).WithObjects(owner, &corev1.Secret{
						ObjectMeta: metav1.ObjectMeta{Name: secretKey.Name, Namespace: secretKey.Namespace},
						Data:       map[string][]byte{TokenKey: []byte(oldToken)},
					}).Build()
					request := reconcile.Request{NamespacedName: client.ObjectKeyFromObject(owner)}
					reconcileWith := func(signer *oidc.Signer) *corev1.Secret {
						t.Helper()
						var reconciler reconcile.Reconciler = &ClientReconciler{Client: kc, Scheme: scheme, Signer: signer}
						if kind == "exporter" {
							reconciler = &ExporterReconciler{Client: kc, Scheme: scheme, Signer: signer}
						}
						if _, err := reconciler.Reconcile(ctx, request); err != nil {
							t.Fatal(err)
						}
						secret := &corev1.Secret{}
						if err := kc.Get(ctx, secretKey, secret); err != nil {
							t.Fatal(err)
						}
						if err := signer.Validate(string(secret.Data[TokenKey])); err != nil {
							t.Fatal(err)
						}
						return secret
					}
					signer := updated
					primary := authenticator.TokenFunc(func(_ context.Context, token string) (*authenticator.Response, bool, error) {
						subject, err := signer.ParseSubject(token)
						if err != nil {
							return nil, false, err
						}
						return &authenticator.Response{User: &user.DefaultInfo{Name: "internal:" + subject}}, true, nil
					})
					fallback := &authentication.StoredTokenAuthenticator{
						Primary: primary, Cache: kc, Reader: kc, Namespace: "lab",
						Issuer: signer.Issuer(), Audience: signer.Audience(), Prefix: "internal:",
					}
					var auth authenticator.Token = primary
					if allowed {
						auth = fallback
					}
					checkAuthentication := func(token string, want bool) {
						t.Helper()
						response, ok, err := auth.AuthenticateToken(ctx, token)
						if ok != want || (err == nil) != want {
							t.Fatalf("authentication ok=%t err=%v; want %t", ok, err, want)
						}
						if ok && response.User.GetName() != "internal:"+kind+":lab:device:uid" {
							t.Fatal("wrong authenticated identity")
						}
					}
					secret := reconcileWith(signer)
					replacement := string(secret.Data[TokenKey])
					if secret.Annotations[authentication.LegacyTokenHashAnnotation] != TokenHash(oldToken) {
						t.Fatal("previous token hash not retained at regeneration")
					}
					checkAuthentication(oldToken, allowed)
					checkAuthentication(replacement, true)
					// Reauthenticating with the replacement does not revoke the old token.
					if err := kc.Get(ctx, request.NamespacedName, owner); err != nil {
						t.Fatal(err)
					}
					owner.SetAnnotations(map[string]string{AuthenticatedTokenHashAnnotation: TokenHash(replacement)})
					if err := kc.Update(ctx, owner); err != nil {
						t.Fatal(err)
					}
					// Disabling fallback affects authentication, never stored credentials.
					auth = primary
					for range 2 {
						secret = reconcileWith(signer)
						if string(secret.Data[TokenKey]) != replacement || secret.Annotations[authentication.LegacyTokenHashAnnotation] != TokenHash(oldToken) {
							t.Fatal("reconcile with fallback off changed the retained credential")
						}
						checkAuthentication(oldToken, false)
					}
					auth = fallback
					checkAuthentication(oldToken, true)
					// A second key change replaces the retained generation.
					signer = rotated
					secret = reconcileWith(signer)
					if secret.Annotations[authentication.LegacyTokenHashAnnotation] != TokenHash(replacement) {
						t.Fatal("second key change did not retain the immediately previous token")
					}
					checkAuthentication(oldToken, false)
					checkAuthentication(replacement, true)
					checkAuthentication(string(secret.Data[TokenKey]), true)
				})
			}
		}
	}
}
