package config

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	api "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authentication"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	apiserverinstall "k8s.io/apiserver/pkg/apis/apiserver/install"
	apiserverv1beta1 "k8s.io/apiserver/pkg/apis/apiserver/v1beta1"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func bearerAuthenticator(t *testing.T, signer *oidc.Signer, config Authentication) *authentication.BearerTokenAuthenticator {
	t.Helper()
	scheme := runtime.NewScheme()
	apiserverinstall.Install(scheme)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	authn, _, err := LoadAuthenticationConfiguration(ctx, scheme, config, signer)
	if err != nil {
		t.Fatal(err)
	}
	return authentication.NewBearerTokenAuthenticator(authn)
}

func authenticateBearer(auth *authentication.BearerTokenAuthenticator, token string) (bool, error) {
	ctx := metadata.NewIncomingContext(context.Background(), metadata.Pairs("authorization", "Bearer "+token))
	_, ok, err := auth.AuthenticateContext(ctx)
	return ok, err
}

func signedToken(t *testing.T, key []byte, issuer, audience string, expiresAt time.Time) string {
	t.Helper()
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer:    issuer,
		Subject:   "exporter:default:test:uid",
		Audience:  []string{audience},
		IssuedAt:  jwt.NewNumericDate(expiresAt.Add(-time.Hour)),
		ExpiresAt: jwt.NewNumericDate(expiresAt),
	}).SignedString(key)
	if err != nil {
		t.Fatal(err)
	}
	return token
}

// Error codes decide whether callers retry or re-authenticate.
func TestInternalTokenAuthenticationErrorCodes(t *testing.T) {
	key := []byte("test-key")
	signer := oidc.NewSigner(key, oidc.InternalIssuer, "jumpstarter")
	auth := bearerAuthenticator(t, signer, Authentication{})
	now := time.Now()

	if ok, err := authenticateBearer(auth, signedToken(t, key, signer.Issuer(), signer.Audience(), now.Add(time.Hour))); !ok || err != nil {
		t.Fatalf("valid token: ok=%v err=%v", ok, err)
	}

	ok, err := authenticateBearer(auth, signedToken(t, key, signer.Issuer(), signer.Audience(), now.Add(-time.Minute)))
	if ok || status.Code(err) != codes.Unauthenticated || !strings.Contains(err.Error(), "token is expired") {
		t.Fatalf("expired token: ok=%v err=%v, want Unauthenticated naming the expiry", ok, err)
	}

	// Telemetry tokens are signed with the controller key for another audience;
	// they must not work as controller credentials.
	telemetryToken, err := signer.WithAudience(oidc.TelemetryAudience).Token("exporter:default:test:uid")
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := authenticateBearer(auth, telemetryToken); ok || err == nil {
		t.Fatalf("telemetry token: ok=%v err=%v, want rejection", ok, err)
	}

	if ok, err := authenticateBearer(auth, signedToken(t, []byte("other-key"), signer.Issuer(), signer.Audience(), now.Add(time.Hour))); ok || err == nil {
		t.Fatalf("foreign key: ok=%v err=%v, want rejection", ok, err)
	}

	// Not an error: the caller reports that no configured issuer matches.
	if ok, err := authenticateBearer(auth, signedToken(t, key, "https://unknown.example.com", signer.Audience(), now.Add(time.Hour))); ok || err != nil {
		t.Fatalf("unknown issuer: ok=%v err=%v, want not recognized", ok, err)
	}
}

func externalIssuerConfig(url, certificateAuthority, prefix string) Authentication {
	return Authentication{
		Internal: Internal{Prefix: "jmp:"},
		JWT: []apiserverv1beta1.JWTAuthenticator{{
			Issuer: apiserverv1beta1.Issuer{
				URL:                  url,
				CertificateAuthority: certificateAuthority,
				Audiences:            []string{"jumpstarter-cli"},
			},
			ClaimMappings: apiserverv1beta1.ClaimMappings{
				Username: apiserverv1beta1.PrefixedClaimOrExpression{Claim: "sub", Prefix: &prefix},
			},
		}},
	}
}

// An external issuer that cannot be reached yet makes only its own tokens
// unavailable.
func TestTokenAuthenticationBeforeExternalDiscovery(t *testing.T) {
	key := []byte("test-key")
	signer := oidc.NewSigner(key, oidc.InternalIssuer, "jumpstarter")
	// Nothing listens here, so discovery cannot complete during the test.
	const external = "https://127.0.0.1:1"
	auth := bearerAuthenticator(t, signer, externalIssuerConfig(external, "", "external:"))
	now := time.Now()

	ok, err := authenticateBearer(auth, signedToken(t, key, external, "jumpstarter-cli", now.Add(time.Hour)))
	if ok || status.Code(err) != codes.Unavailable {
		t.Fatalf("valid token before discovery: ok=%v err=%v, want Unavailable", ok, err)
	}
	ok, err = authenticateBearer(auth, signedToken(t, key, external, "jumpstarter-cli", now.Add(-time.Minute)))
	if ok || status.Code(err) != codes.Unauthenticated {
		t.Fatalf("expired token before discovery: ok=%v err=%v, want Unauthenticated", ok, err)
	}
	if ok, err := authenticateBearer(auth, signedToken(t, key, signer.Issuer(), signer.Audience(), now.Add(time.Hour))); !ok || err != nil {
		t.Fatalf("internal token: ok=%v err=%v, want accepted", ok, err)
	}
}

func TestStoredTokenFallbackDefault(t *testing.T) {
	scheme := runtime.NewScheme()
	apiserverinstall.Install(scheme)
	if err := api.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	signer := oidc.NewSigner([]byte("test-key"), oidc.InternalIssuer, "jumpstarter")
	for _, format := range []string{"config", "authentication"} {
		for _, setting := range []string{"", "allowStoredTokenFallback: false", "allowStoredTokenFallback: true"} {
			t.Run(format+"/"+setting, func(t *testing.T) {
				ctx := t.Context()
				raw := fmt.Sprintf("authentication:\n  internal:\n    prefix: 'internal:'\n    %s\n", setting)
				if format == "authentication" {
					raw = fmt.Sprintf("apiVersion: %s\nkind: AuthenticationConfiguration\ninternal:\n  prefix: 'internal:'\n  %s\n", api.GroupVersion, setting)
				}
				cm := &corev1.ConfigMap{ObjectMeta: metav1.ObjectMeta{Name: "controller", Namespace: "lab"},
					Data: map[string]string{"router": "{}", format: raw}}
				kc := fake.NewClientBuilder().WithScheme(scheme).WithObjects(cm).Build()
				loaded, err := LoadConfiguration(ctx, kc, scheme, client.ObjectKeyFromObject(cm), signer)
				if err != nil {
					t.Fatal(err)
				}
				if loaded.AllowStoredTokenFallback != (setting != "allowStoredTokenFallback: false") {
					t.Fatal("wrong stored-token fallback default or explicit override")
				}
			})
		}
	}
}

// externalIssuer serves an OIDC provider's discovery and key documents. It
// returns the provider's URL, its CA, and the key that signs its tokens.
func externalIssuer(t *testing.T) (string, string, *ecdsa.PrivateKey) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	point, err := key.PublicKey.Bytes() // 0x04 || X || Y
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	server := httptest.NewTLSServer(mux)
	t.Cleanup(server.Close)
	mux.HandleFunc("/.well-known/openid-configuration", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = fmt.Fprintf(w, `{"issuer":%q,"jwks_uri":%q}`, server.URL, server.URL+"/jwks")
	})
	mux.HandleFunc("/jwks", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = fmt.Fprintf(w, `{"keys":[{"kty":"EC","crv":"P-256","alg":"ES256","use":"sig","x":%q,"y":%q}]}`,
			base64.RawURLEncoding.EncodeToString(point[1:33]), base64.RawURLEncoding.EncodeToString(point[33:]))
	})
	return server.URL, string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})), key
}

// Only tokens the controller signed are internal, whatever the username says.
// The external issuer here is misconfigured to map its users into the internal
// prefix.
func TestInternalTokensAreMarkedByIssuer(t *testing.T) {
	const subject = "exporter:default:test:uid"
	signer := oidc.NewSigner([]byte("test-key"), oidc.InternalIssuer, "jumpstarter")
	url, certificateAuthority, key := externalIssuer(t)
	auth := bearerAuthenticator(t, signer, externalIssuerConfig(url, certificateAuthority, "internal:"))

	authenticate := func(token string) *authenticator.Response {
		t.Helper()
		ctx := metadata.NewIncomingContext(context.Background(), metadata.Pairs("authorization", "Bearer "+token))
		// Discovery runs in the background after the authenticator is created.
		deadline := time.Now().Add(5 * time.Second)
		for {
			resp, ok, err := auth.AuthenticateContext(ctx)
			if ok && err == nil {
				return resp
			}
			if time.Now().After(deadline) {
				t.Fatalf("authenticator did not initialize: %v", err)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}

	internalToken, err := signer.Token(subject)
	if err != nil {
		t.Fatal(err)
	}
	internal := authenticate(internalToken).User
	if internal.GetName() != "jmp:"+subject || !authentication.IsInternal(internal) {
		t.Errorf("controller token: got %q internal=%v, want the configured prefix and internal", internal.GetName(), authentication.IsInternal(internal))
	}

	externalToken, err := jwt.NewWithClaims(jwt.SigningMethodES256, jwt.RegisteredClaims{
		Issuer: url, Subject: subject, Audience: []string{"jumpstarter-cli"},
		ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour)),
	}).SignedString(key)
	if err != nil {
		t.Fatal(err)
	}
	forged := authenticate(externalToken).User
	if forged.GetName() != "internal:"+subject || authentication.IsInternal(forged) {
		t.Errorf("external token: got %q internal=%v, want the mapped name and not internal", forged.GetName(), authentication.IsInternal(forged))
	}
}
