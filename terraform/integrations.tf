# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

locals {
  temporal_server_apps = module.charmed_temporal.applications.temporal
  temporal_frontend    = local.temporal_server_apps.frontend
}

# Temporal UI ingress (server model)

resource "juju_integration" "ui_ingress_to_certificates" {
  model_uuid = var.server_model_uuid

  application {
    name     = module.temporal_ui_ingress.app_name
    endpoint = module.temporal_ui_ingress.requires.certificates
  }
  application {
    name     = module.self_signed_certificates.app_name
    endpoint = module.self_signed_certificates.provides.certificates.endpoint
  }
}

resource "juju_integration" "ui_to_ingress" {
  model_uuid = var.server_model_uuid

  application {
    name     = module.charmed_temporal.ui_nginx_route_requirer.app_name
    endpoint = module.charmed_temporal.ui_nginx_route_requirer.requires
  }
  application {
    name     = module.temporal_ui_ingress.app_name
    endpoint = module.temporal_ui_ingress.provides.nginx_route
  }
}

# Temporal server -> COS Lite (cross-model)

resource "juju_integration" "server_metrics_to_prometheus" {
  for_each   = local.temporal_server_apps
  model_uuid = var.server_model_uuid

  application {
    offer_url = module.cos_lite.offers.prometheus_metrics_endpoint.url
  }
  application {
    name     = each.value.app_name
    endpoint = each.value.provides.metrics_endpoint
  }
}

# Logs and dashboards come from the frontend only, so the UATs find a single
# temporal-k8s stream in Loki.
resource "juju_integration" "frontend_logging_to_loki" {
  model_uuid = var.server_model_uuid

  application {
    offer_url = module.cos_lite.offers.loki_logging.url
  }
  application {
    name     = local.temporal_frontend.app_name
    endpoint = local.temporal_frontend.requires.logging
  }
}

resource "juju_integration" "frontend_dashboard_to_grafana" {
  model_uuid = var.server_model_uuid

  application {
    offer_url = module.cos_lite.offers.grafana_dashboards.url
  }
  application {
    name     = local.temporal_frontend.app_name
    endpoint = local.temporal_frontend.provides.grafana_dashboard
  }
}

# Python worker -> COS Lite (cross-model)

resource "juju_integration" "worker_python_metrics_to_prometheus" {
  model_uuid = var.workers_model_uuid

  application {
    offer_url = module.cos_lite.offers.prometheus_metrics_endpoint.url
  }
  application {
    name     = module.temporal_worker_python.app_name
    endpoint = module.temporal_worker_python.provides.metrics_endpoint
  }
}

resource "juju_integration" "worker_python_logging_to_loki" {
  model_uuid = var.workers_model_uuid

  application {
    offer_url = module.cos_lite.offers.loki_logging.url
  }
  application {
    name     = module.temporal_worker_python.app_name
    endpoint = module.temporal_worker_python.requires.logging
  }
}

resource "juju_integration" "worker_python_dashboard_to_grafana" {
  model_uuid = var.workers_model_uuid

  application {
    offer_url = module.cos_lite.offers.grafana_dashboards.url
  }
  application {
    name     = module.temporal_worker_python.app_name
    endpoint = module.temporal_worker_python.provides.grafana_dashboard
  }
}
