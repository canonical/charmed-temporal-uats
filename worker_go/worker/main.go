// Copyright 2025 Canonical Ltd.
// See LICENSE file for licensing details.

package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"log"
	"net/http"
	"net/url"
	"os"
	"time"

	"go.temporal.io/sdk/client"
	"go.temporal.io/sdk/worker"

	"github.com/canonical/charmed-temporal-uats/helloworld"
)

// oidcApiKey fetches a token once from the exchange URI the charm injects
// for auth-provider=google (TEMPORAL_OIDC_TOKEN_URI). A production worker
// should exchange a service-account credential for a short-lived ID token
// and keep it refreshed; this test workload lives shorter than the token's
// lifetime, so a single static fetch is enough.
func oidcApiKey() string {
	client := &http.Client{Timeout: 30 * time.Second}
	resp, err := client.PostForm(os.Getenv("TEMPORAL_OIDC_TOKEN_URI"), url.Values{})
	if err != nil {
		log.Fatalln("OIDC token fetch failed:", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		log.Fatalln("OIDC token fetch returned non-200 status:", resp.Status)
	}
	var out struct {
		IDToken string `json:"id_token"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		log.Fatalln("OIDC token decode failed:", err)
	}
	return out.IDToken
}

func main() {
	host := os.Getenv("TEMPORAL_HOST")
	namespace := os.Getenv("TEMPORAL_NAMESPACE")
	taskQueue := os.Getenv("TEMPORAL_QUEUE")

	// The client and worker are heavyweight objects that should be created once per process.
	options := client.Options{
		HostPort:  host,
		Namespace: namespace,
	}
	if os.Getenv("TEMPORAL_AUTH_PROVIDER") == "google" {
		options.Credentials = client.NewAPIKeyStaticCredentials(oidcApiKey())
		log.Println("Using Google OIDC credentials for Temporal auth")
	}
	if cas := os.Getenv("TEMPORAL_TLS_ROOT_CAS"); cas != "" {
		pool := x509.NewCertPool()
		if !pool.AppendCertsFromPEM([]byte(cas)) {
			log.Fatalln("failed to parse TEMPORAL_TLS_ROOT_CAS")
		}
		options.ConnectionOptions.TLS = &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
		log.Println("Using TLS with provided root CAs")
	}

	c, err := client.Dial(options)
	if err != nil {
		log.Fatalln("Unable to create client", err)
	}
	defer c.Close()

	w := worker.New(c, taskQueue, worker.Options{})

	w.RegisterWorkflow(helloworld.Workflow)
	w.RegisterActivity(helloworld.Activity)

	err = w.Run(worker.InterruptCh())
	if err != nil {
		log.Fatalln("Unable to start worker", err)
	}
}
