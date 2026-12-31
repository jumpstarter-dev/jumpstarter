package oidc

import (
	"context"
	"crypto/hkdf"
	"crypto/rand"
	"crypto/sha256"
	"fmt"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/user"
)

const defaultTokenLifetime = 365 * 24 * time.Hour

// InternalIssuer names the controller in the tokens it signs. Nothing serves the
// URL; it stays because tokens already issued carry it.
const InternalIssuer = "https://localhost:8085"

// TelemetryAudience is the audience of tokens that the controller issues for
// TelemetryService calls. The controller and router reject them.
const TelemetryAudience = "https://jumpstarter.dev/telemetry"

// Signer issues and verifies the controller's own tokens. Only holders of
// CONTROLLER_KEY verify them, so they are signed with HMAC, which needs no
// post-quantum replacement.
type Signer struct {
	key           []byte
	issuer        string
	audience      string
	tokenLifetime time.Duration
}

func NewSigner(key []byte, issuer, audience string) *Signer {
	return &Signer{
		key:      key,
		issuer:   issuer,
		audience: audience,
	}
}

func NewSignerFromSeed(seed []byte, issuer, audience string) (*Signer, error) {
	key, err := hkdf.Key(sha256.New, seed, nil, "jumpstarter internal token HS256", sha256.Size)
	if err != nil {
		return nil, err
	}
	return NewSigner(key, issuer, audience), nil
}

// WithAudience returns a signer with the same key and issuer that signs and
// accepts only tokens for audience.
func (k *Signer) WithAudience(audience string) *Signer {
	signer := *k
	signer.audience = audience
	return &signer
}

func (k *Signer) Issuer() string {
	return k.issuer
}

func (k *Signer) Audience() string {
	return k.audience
}

func (k *Signer) SetTokenLifetime(d time.Duration) {
	k.tokenLifetime = d
}

func (k *Signer) Validate(token string) error {
	_, err := k.ParseSubject(token)
	return err
}

// ParseSubject validates the token and returns the subject claim.
func (k *Signer) ParseSubject(token string) (string, error) {
	claims := &jwt.RegisteredClaims{}
	_, err := jwt.ParseWithClaims(token, claims, func(t *jwt.Token) (any, error) {
		return k.key, nil
	},
		jwt.WithValidMethods([]string{
			jwt.SigningMethodHS256.Alg(),
		}),
		jwt.WithIssuer(k.issuer),
		jwt.WithAudience(k.audience),
		jwt.WithExpirationRequired(),
	)
	if err != nil {
		return "", err
	}
	return claims.Subject, nil
}

// tokenAuthenticator verifies the tokens k signs. Like the authenticators of
// external issuers, it reports a token of another issuer as not recognized
// rather than as an error.
func (k *Signer) tokenAuthenticator(prefix string) authenticator.Token {
	return authenticator.TokenFunc(func(_ context.Context, token string) (*authenticator.Response, bool, error) {
		if claims, err := tokenClaims(token); err != nil || claims.Issuer != k.issuer {
			return nil, false, nil
		}
		subject, err := k.ParseSubject(token)
		if err != nil {
			return nil, false, fmt.Errorf("verify internal token: %w", err)
		}
		return &authenticator.Response{User: &user.DefaultInfo{Name: prefix + subject}}, true, nil
	})
}

func (k *Signer) TokenExpiry(tokenString string) (time.Time, error) {
	claims, err := tokenClaims(tokenString)
	if err != nil {
		return time.Time{}, err
	}
	if claims.ExpiresAt == nil {
		return time.Time{}, nil
	}
	return claims.ExpiresAt.Time, nil
}

func (k *Signer) TokenLifetime(tokenString string) (time.Duration, error) {
	claims, err := tokenClaims(tokenString)
	if err != nil {
		return 0, err
	}
	if claims.IssuedAt == nil || claims.ExpiresAt == nil {
		return 0, nil
	}
	return claims.ExpiresAt.Sub(claims.IssuedAt.Time), nil
}

func tokenClaims(tokenString string) (*jwt.RegisteredClaims, error) {
	parser := jwt.NewParser(jwt.WithoutClaimsValidation())
	claims := &jwt.RegisteredClaims{}
	if _, _, err := parser.ParseUnverified(tokenString, claims); err != nil {
		return nil, err
	}
	return claims, nil
}

func (k *Signer) Token(
	subject string,
) (string, error) {
	lifetime := k.tokenLifetime
	if lifetime == 0 {
		lifetime = defaultTokenLifetime
	}
	now := time.Now()
	return k.sign(subject, now, now.Add(lifetime))
}

// TokenWithExpiry signs a token for subject that expires at expiresAt.
func (k *Signer) TokenWithExpiry(subject string, expiresAt time.Time) (string, error) {
	return k.sign(subject, time.Now(), expiresAt)
}

func (k *Signer) sign(subject string, issuedAt, expiresAt time.Time) (string, error) {
	return jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		ID:        rand.Text(), // HMAC is deterministic, and rotation needs every token to differ
		Issuer:    k.issuer,
		Subject:   subject,
		Audience:  []string{k.audience},
		IssuedAt:  jwt.NewNumericDate(issuedAt),
		ExpiresAt: jwt.NewNumericDate(expiresAt),
	}).SignedString(k.key)
}
