# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

variable "server_model_uuid" {
  description = "UUID of the Juju model to deploy the Temporal server applications into."
  type        = string
}

variable "server_model_name" {
  description = "Name of the Juju model hosting the Temporal server. Used to build the frontend address for the workers."
  type        = string
}

variable "workers_model_uuid" {
  description = "UUID of the Juju model to deploy the Temporal workers into."
  type        = string
}

variable "cos_model_uuid" {
  description = "UUID of the Juju model to deploy COS Lite into."
  type        = string
}

variable "temporal_channel" {
  description = "Channel for the temporal-k8s, temporal-admin-k8s and temporal-ui-k8s charms."
  type        = string
  default     = "1.31/edge"
}

variable "temporal_worker_channel" {
  description = "Channel for the temporal-worker-k8s charm."
  type        = string
  default     = "2.0/edge"
}

variable "postgresql_channel" {
  description = "Channel for the postgresql-k8s charm."
  type        = string
  default     = "14/stable"
}

variable "postgresql_base" {
  description = "Base for the postgresql-k8s charm (14/* runs on ubuntu@22.04, 16/* on ubuntu@24.04)."
  type        = string
  default     = "ubuntu@22.04"
}

variable "nginx_ingress_integrator_channel" {
  description = "Channel for the nginx-ingress-integrator charm."
  type        = string
  default     = "latest/stable"
}

variable "self_signed_certificates_channel" {
  description = "Channel for the self-signed-certificates charm."
  type        = string
  default     = "1/stable"
}

variable "worker_python_image" {
  description = "OCI image for the Python Temporal worker."
  type        = string
  default     = "localhost:5000/worker-python:dev"
}

variable "worker_go_image" {
  description = "OCI image for the Go Temporal worker."
  type        = string
  default     = "localhost:5000/worker-go:dev"
}
