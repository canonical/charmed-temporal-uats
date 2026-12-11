# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Temporal server model

module "charmed_temporal" {
  source = "git::https://github.com/canonical/charmed-temporal-solutions//modules/charmed-temporal?ref=track/1.31"

  model_uuid = var.server_model_uuid

  temporal_server = {
    channel = var.temporal_channel
    config = {
      num-history-shards         = "1"
      auth-enabled               = "false"
      persistence-max-conns      = "6"
      persistence-max-idle-conns = "4"
      visibility-max-conns       = "3"
      visibility-max-idle-conns  = "2"
    }
  }

  temporal_admin = {
    channel = var.temporal_channel
  }

  temporal_ui = {
    channel = var.temporal_channel
    config = {
      tls-secret-name = ""
    }
  }

  postgresql = {
    app_name = "postgresql-k8s"
    channel  = var.postgresql_channel
    base     = var.postgresql_base
    config = {
      profile = "testing"
    }
  }

  # Session pooling holds server connections open; keep the temporal servers'
  # totals under this cap so temporal-admin can still run schema migrations.
  pgbouncer = {
    config = {
      max_db_connections = "25"
    }
  }

  # COS is wired directly to the COS Lite offers in integrations.tf.
  cos_configuration = false
}

module "temporal_ui_ingress" {
  source = "git::https://github.com/canonical/nginx-ingress-integrator-operator//terraform?ref=rev514"

  model_uuid = var.server_model_uuid
  app_name   = "temporal-ui-ingress"
  channel    = var.nginx_ingress_integrator_channel
  config = {
    ingress-class    = "nginx"
    backend-protocol = "HTTP"
    service-hostname = "temporal-ui-k8s"
  }
}

module "self_signed_certificates" {
  source = "git::https://github.com/canonical/self-signed-certificates-operator//terraform?ref=rev750"

  model_uuid = var.server_model_uuid
  channel    = var.self_signed_certificates_channel
}

# Temporal workers model

module "temporal_worker_python" {
  source = "git::https://github.com/canonical/temporal-worker-k8s-operator//terraform?ref=track/2.0"

  model_uuid = var.workers_model_uuid
  app_name   = "temporal-worker-k8s-python"
  channel    = var.temporal_worker_channel
  image = {
    image = var.worker_python_image
  }
  config = {
    host      = "${module.charmed_temporal.applications.temporal.frontend.app_name}.${var.server_model_name}:7233"
    queue     = "worker-python-queue"
    namespace = "worker-python-namespace"
  }
}

module "temporal_worker_go" {
  source = "git::https://github.com/canonical/temporal-worker-k8s-operator//terraform?ref=track/2.0"

  model_uuid = var.workers_model_uuid
  app_name   = "temporal-worker-k8s-go"
  channel    = var.temporal_worker_channel
  image = {
    image = var.worker_go_image
  }
  config = {
    host      = "${module.charmed_temporal.applications.temporal.frontend.app_name}.${var.server_model_name}:7233"
    queue     = "worker-go-queue"
    namespace = "worker-go-namespace"
  }
}

# COS model

module "cos_lite" {
  source = "git::https://github.com/canonical/observability-stack//terraform/cos-lite?ref=tf-cos-lite-3.1.3"

  model = {
    uuid = var.cos_model_uuid
  }
  internal_tls = false
}
