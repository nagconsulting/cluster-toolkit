# Copyright 2026 "Google LLC"
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The IAP gateway: one HTTPS load balancer behind Identity-Aware Proxy per
project, routing <name>.<domain> to the backend services of the project's
web apps.

The gateway is a Cluster Toolkit deployment with two groups, each deployed
with `gcluster deploy --only`. "certificate" holds the wildcard certificate
and is created once. "lb" holds the load balancer, whose URL map is rendered
from ROUTE_SOURCES on every sync, so the routes never drift from what OFE
knows about. A URL map needs a backend service, so the lb group is destroyed
while no app has a route.

Publishing another app: create its backend service with
community/modules/network/iap-backend-service in the app's own blueprint
(the app verifies IAP's signed header, as the desktop broker does), add a
route source below, and call sync_project() after the app is deployed and
before it is destroyed (as clusterinfo does for desktops).
"""

import fcntl
import json
import logging
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from django.template import engines as template_engines
from django.urls import reverse

from website.settings import SITE_NAME
from . import cloud_info
from . import utils
from ..models import Cluster, IAPGateway

logger = logging.getLogger(__name__)



@dataclass(frozen=True)
class Route:
    """One app the gateway publishes, at https://<name>.<domain><path>."""

    name: str             # hostname label under the gateway's domain
    backend_service: str  # its iap-backend-service's name, in the project
    title: str            # what the gateways page calls it
    resource: object      # the record it belongs to: sync's exclude
    link: str             # that record's page in OFE
    path: str = "/"
    # How long the app may take to come up after its host starts, during
    # which a failing health check reads as "starting"; None if it serves as
    # soon as the host is up.
    install_seconds: Optional[int] = None
    # Whether its record is still being deployed, so its backend service may
    # not exist or be serving yet.
    deploying: bool = False


# A desktop is routable while its cluster's backend services exist.
_DEPLOYED_CLUSTER_STATES = ("i", "r", "re", "s")


def cluster_desktop_routes(project_id):
    """Remote desktops of the project's clusters (cluster Remote Desktops)."""
    titles = {"login": "Login node desktop", "viz": "Visualization desktop"}
    clusters = Cluster.objects.filter(
        cloud_state="m", status__in=_DEPLOYED_CLUSTER_STATES
    ).order_by("id")
    for cluster in clusters:
        if cluster.project_id != project_id:
            continue
        for target in cluster.desktop_targets():
            yield Route(
                name=cluster.desktop_name(target),
                backend_service=cluster.desktop_backend_name(target),
                title=f"{titles[target]}: {cluster.name}",
                resource=cluster,
                link=reverse("cluster-detail", kwargs={"pk": cluster.pk}),
                path="/vnc.html",
                install_seconds=DESKTOP_INSTALL_SECONDS,
                deploying=cluster.status in _DEPLOYING_CLUSTER_STATES,
            )


# Each app's routes in a project: a function (project_id) -> iterable of
# Route. Hostnames must be unique across sources.
ROUTE_SOURCES = (cluster_desktop_routes,)


# A desktop host installs its desktop after it boots, and fails the load
# balancer's health check until that is done. Matches
# login_startup_scripts_timeout in cluster_config.yaml.j2.
DESKTOP_INSTALL_SECONDS = 1800

# Cluster states in which its desktops may not exist or be installed yet.
_DEPLOYING_CLUSTER_STATES = ("n", "c", "i", "re")


def backend_state(credentials, backend_service, install_seconds=None,
                  deploying=False):
    """An app's state from its backend service's health check: the check
    whose failure the load balancer reports as "no healthy upstream".
    {"state": state, "healthy": n, "total": m}, counting endpoints, where
    state is

      ready      an endpoint passes the health check
      starting   none does yet: the check has not run, the app is still
                 being deployed, or a host started less than
                 install_seconds ago
      unhealthy  none does, after that, or the backend service is missing
      unknown    the health could not be read
    """
    try:
        endpoints = cloud_info.get_backend_health(credentials, backend_service)
        if endpoints is None:  # the backend service does not exist
            return {"state": "starting" if deploying else "unhealthy",
                    "healthy": 0, "total": 0}
        healthy = sum(1 for _, state in endpoints if state == "HEALTHY")
        if healthy:
            state = "ready"
        elif deploying or not endpoints or (install_seconds and any(
            _recently_started(credentials, link, install_seconds)
            for link, _ in endpoints
        )):
            state = "starting"
        else:
            state = "unhealthy"
        return {"state": state, "healthy": healthy, "total": len(endpoints)}
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not read health of %s", backend_service,
                       exc_info=True)
        return {"state": "unknown", "healthy": None, "total": None}


def desktop_states(cluster):
    """{target: state} for each of a cluster's desktops (backend_state). The
    cluster itself is ready once Slurm is; its desktops keep installing for
    up to DESKTOP_INSTALL_SECONDS after their hosts start."""
    credentials = cluster.cloud_credential.detail
    deploying = cluster.status in _DEPLOYING_CLUSTER_STATES
    return {
        target: backend_state(
            credentials, cluster.desktop_backend_name(target),
            DESKTOP_INSTALL_SECONDS, deploying,
        )["state"]
        for target in cluster.desktop_targets()
    }


def _recently_started(credentials, instance_link, seconds):
    started = cloud_info.get_instance_last_start(credentials, instance_link)
    if not started:
        return False
    started = datetime.fromisoformat(started.replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - started < timedelta(seconds=seconds)


def sync_project(project_id, exclude=None):
    """Bring the project's gateway, if it has one, in line with its apps.

    Call after an app's routes change, and with exclude=<its record> before
    destroying its backend services: a URL map that still names a backend
    service stops it from being deleted. Returns False if there is no ready
    gateway (the app is then reachable only some other way).
    """
    gateway = IAPGateway.for_project(project_id)
    if gateway is None:
        return False
    IAPGatewayInfo(gateway).sync(exclude=exclude)
    return True


def get_log_file(gateway) -> Path:
    """The gateway's gcluster.log, shown on the gateways page."""
    return _base_dir(gateway) / utils.GCLUSTER_LOG


def _base_dir(gateway) -> Path:
    return utils.load_config()["baseDir"] / "iap_gateways" / f"gateway_{gateway.id}"


class IAPGatewayInfo:
    """Deploys, updates and destroys one IAPGateway."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.gateway_dir = _base_dir(gateway)
        self.deployment_name = f"ofe-iap-{gateway.id}"

    # ------------------------------------------------------------ lifecycle

    def deploy(self):
        """Create the certificate, then route any existing apps."""
        self._set_status("c")
        try:
            with self._locked():
                self._render(exclude=None)
                self._gcluster("deploy", "certificate")
                self._record_certificate_dns()
            self._set_status("r")
            self.sync()
        except Exception:
            self._set_status("e")
            raise

    def sync(self, exclude=None):
        """Bring the load balancer's routes in line with the database.

        exclude: a record whose routes to leave out (see sync_project).
        """
        if self.gateway.status not in ("r", "u"):
            logger.info("IAP gateway %s is not ready; not syncing", self.gateway)
            return
        self._set_status("u")
        try:
            with self._locked():
                if self.routes(exclude):
                    self._render(exclude)
                    # Set first: a failed deploy may still create resources.
                    self._set_load_balancer_deployed(True)
                    self._gcluster("deploy", "lb")
                elif self.gateway.load_balancer_deployed:
                    # Destroyed with the deployment folder last rendered, which
                    # still has routes: a URL map with none is invalid.
                    self._gcluster("destroy", "lb")
                    self._set_load_balancer_deployed(False)
            self._set_status("r")
        except Exception:
            self._set_status("e")
            raise

    def destroy(self):
        """Remove the load balancer and the certificate."""
        if self.routes(exclude=None):
            raise RuntimeError(
                "Remove every app routed through this IAP gateway (listed on "
                "its page) before destroying it."
            )
        self._set_status("t")
        try:
            with self._locked():
                if not self._deployment_dir().is_dir():
                    # Never rendered (gcluster create failed): nothing exists.
                    self._render(exclude=None)
                if self.gateway.load_balancer_deployed:
                    self._gcluster("destroy", "lb")
                    self._set_load_balancer_deployed(False)
                self._gcluster("destroy", "certificate")
            self.gateway.certificate_dns_record = ""
            self.gateway.save(update_fields=["certificate_dns_record"])
            self._set_status("d")
        except Exception:
            self._set_status("e")
            raise

    # ------------------------------------------------------------ queries

    def routes(self, exclude=None):
        """[{host, url, backend_service, title, link}] for every route the
        gateway serves, from ROUTE_SOURCES."""
        project_id = self.gateway.project_id
        routes = []
        for route in self._project_routes(exclude):
            host = self.gateway.hostname(route.name)
            routes.append({
                "host": host,
                "url": f"https://{host}{route.path}",
                "backend_service": (
                    f"projects/{project_id}/global/backendServices/"
                    f"{route.backend_service}"
                ),
                "title": route.title,
                "link": route.link,
            })
        return routes

    def route_states(self):
        """{host: backend_state} for every route, for the gateway's page.
        While the gateway is updating its routes, a newly routed app's backend
        service may not exist yet, so it reads as starting."""
        credentials = self.gateway.cloud_credential.detail
        updating = self.gateway.status == "u"
        return {
            self.gateway.hostname(route.name): backend_state(
                credentials, route.backend_service, route.install_seconds,
                deploying=updating or route.deploying,
            )
            for route in self._project_routes(exclude=None)
        }

    def _project_routes(self, exclude):
        for source in ROUTE_SOURCES:
            for route in source(self.gateway.project_id):
                if exclude is None or route.resource != exclude:
                    yield route

    def dns_status(self):
        """The records the gateway needs, each with what public DNS answers
        for it now: state "ok", "outdated", "missing" or "unknown", and the
        values "found"."""

        def check(record):
            # Any name under the wildcard will do.
            name = record["name"].rstrip(".").replace("*", "ofe-check", 1)
            expected = record["data"].rstrip(".").lower()
            try:
                found = cloud_info.get_public_dns_records(name, record["type"])
            except Exception:  # pylint: disable=broad-except
                logger.warning("Could not look up %s", name, exc_info=True)
                return {**record, "state": "unknown", "found": []}
            if expected in found:
                state = "ok"
            else:
                state = "outdated" if found else "missing"
            return {**record, "state": state, "found": found}

        return [check(record) for record in self.gateway.dns_records()]

    def certificate_state(self):
        """The certificate's state (ACTIVE, PROVISIONING, FAILED), None
        before it exists, or "UNKNOWN" if it cannot be read. It becomes
        ACTIVE some time after its DNS record resolves."""
        try:
            return cloud_info.get_managed_certificate_state(
                self.gateway.cloud_credential.detail, self.deployment_name
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning("Could not read certificate state", exc_info=True)
            return "UNKNOWN"

    # ------------------------------------------------------------ internals

    def _credentials_file(self):
        return self.gateway_dir / "cloud_credentials"

    def _deployment_dir(self):
        return self.gateway_dir / self.deployment_name

    def _render(self, exclude):
        """Write the blueprint for the current routes and `gcluster create`
        the deployment folder from it."""
        self.gateway_dir.mkdir(parents=True, exist_ok=True)
        credentials = self._credentials_file()
        credentials.write_text(self.gateway.cloud_credential.detail + "\n")
        credentials.chmod(0o600)

        template = template_engines["django"].get_template(
            "blueprint/iap_gateway.yaml.j2"
        )
        blueprint = template.render(
            {
                "deployment_name": self.deployment_name,
                "project_id": self.gateway.project_id,
                "site_name": SITE_NAME,
                "state_bucket": utils.get_terraform_state_bucket(),
                "state_prefix": utils.terraform_state_prefix(
                    "iap_gateway", self.gateway.id
                ),
                "gateway": self.gateway,
                "routes": self.routes(exclude),
            }
        )
        (self.gateway_dir / "gateway.yaml").write_text(blueprint)
        utils.run_gcluster(
            self.gateway_dir, "create", "gateway.yaml", "-w",
            credentials_file=credentials,
        )

    def _gcluster(self, command, group):
        """`gcluster deploy|destroy` one group of the deployment."""
        try:
            utils.run_gcluster(
                self.gateway_dir, command, self.deployment_name,
                "--only", group, "--auto-approve",
                credentials_file=self._credentials_file(),
            )
        except subprocess.CalledProcessError as err:
            logger.error("gcluster %s of %s failed for %s", command, group,
                         self.gateway, exc_info=err)
            if err.stdout:
                logger.info("gcluster output:\n%s\n", err.stdout.decode("utf-8"))
            raise

    def _record_certificate_dns(self):
        state = utils.get_terraform_state(
            self._deployment_dir() / "certificate",
            {"GOOGLE_APPLICATION_CREDENTIALS": str(self._credentials_file())},
        )
        # The wildcard is the only domain, so there is one record.
        [record] = state["outputs"]["dns_records_gateway_certificate"]["value"]
        self.gateway.certificate_dns_record = json.dumps(record)
        self.gateway.save(update_fields=["certificate_dns_record"])

    def _set_status(self, status):
        self.gateway.status = status
        self.gateway.save(update_fields=["status"])

    def _set_load_balancer_deployed(self, deployed):
        self.gateway.load_balancer_deployed = deployed
        self.gateway.save(update_fields=["load_balancer_deployed"])

    @contextmanager
    def _locked(self):
        # Clusters starting and stopping at once each sync the gateway: one
        # render and gcluster run at a time in its folder.
        self.gateway_dir.mkdir(parents=True, exist_ok=True)
        with (self.gateway_dir / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
