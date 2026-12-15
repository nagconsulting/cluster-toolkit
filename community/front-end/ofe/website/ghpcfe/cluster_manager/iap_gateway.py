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
from ROUTE_SOURCES whenever a sync finds the routes changed, so they never
drift from what OFE knows about. A URL map needs a backend service, so the
lb group is destroyed while no app has a route.

Publishing another app: create its backend service with
community/modules/network/iap-backend-service in the app's own blueprint
(the app verifies IAP's signed header, as the desktop broker does), add a
route source below, and call sync_project() after the app is deployed, and
with only_remove=True before it is redeployed or (also excluding it)
destroyed, as clusterinfo does for desktops.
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

import yaml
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


class GatewayNotReady(RuntimeError):
    """The gateway may still route to backend services that are about to be
    deleted, and is not ready to stop: the message says what to do."""


def sync_project(project_id, exclude=None, only_remove=False):
    """Bring the project's gateway, if it has one, in line with its apps.

    Call after an app's routes change. Before deleting an app's backend
    services, call with only_remove=True, and exclude=<its record> if the
    whole app is going, and let errors propagate: a URL map that still names
    a backend service stops it from being deleted. Returns False if there is
    no ready gateway (the app is then reachable only some other way).
    """
    gateway = IAPGateway.in_project(project_id)
    if gateway is None:
        return False
    return IAPGatewayInfo(gateway).sync(exclude=exclude,
                                        only_remove=only_remove)


def get_log_file(gateway) -> Path:
    """The gateway's gcluster.log, shown on the gateways page."""
    return _base_dir(gateway) / utils.GCLUSTER_LOG


def _base_dir(gateway) -> Path:
    return utils.load_config()["baseDir"] / "iap_gateways" / f"gateway_{gateway.id}"


def _deployment_name(gateway) -> str:
    return f"ofe-iap-{gateway.id}"


_BLUEPRINT = "gateway.yaml"
_CERTIFICATE = "certificate"
_LB = "lb"


def blueprint(gateway, routes) -> dict:
    """The gateway's Cluster Toolkit blueprint, its load balancer routing
    routes ([{host, backend_service}]).

    Each group has its own state: one prefix for the whole blueprint would
    put both groups' state in one object. The certificate is created once
    and kept, as it is authorised by a DNS record, which would change if the
    authorisation were recreated. The load balancer is deployed whenever the
    routes change, and destroyed while there are none: a URL map needs at
    least one backend service.
    """
    name = _deployment_name(gateway)
    project_id = gateway.project_id
    bucket = utils.get_terraform_state_bucket()
    prefix = utils.terraform_state_prefix("iap_gateway", gateway.id)

    def backend(group):
        return {"type": "gcs",
                "configuration": {"bucket": bucket, "prefix": f"{prefix}/{group}"}}

    return {
        "blueprint_name": name,
        "vars": {
            "project_id": project_id,
            "deployment_name": name,
            "labels": {"created_by": SITE_NAME},
        },
        "deployment_groups": [{
            "group": _CERTIFICATE,
            "terraform_backend": backend(_CERTIFICATE),
            "modules": [{
                "id": "gateway_certificate",
                "source": "community/modules/network/managed-certificate",
                "outputs": ["dns_records"],
                "settings": {"name": name, "domains": [f"*.{gateway.domain}"]},
            }],
        }, {
            "group": _LB,
            "terraform_backend": backend(_LB),
            "modules": [{
                "id": "gateway_lb",
                "source": "community/modules/network/ext-app-lb",
                "settings": {
                    "name": name,
                    "address": gateway.address,
                    # managed-certificate's certificate_map. Not
                    # $(gateway_certificate.certificate_map): `gcluster
                    # create -w` clears the outputs one group passes the
                    # next, so `deploy --only lb` could not read it.
                    "certificate_map": (
                        f"projects/{project_id}/locations/global/"
                        f"certificateMaps/{name}"
                    ),
                    "routes": _route_keys(routes),
                },
            }],
        }],
    }


def _route_keys(routes):
    """Routes as the load balancer has them: [{host, backend_service}], in
    host order, so two sets of routes compare equal when it would route the
    same."""
    return sorted(
        ({"host": r["host"], "backend_service": r["backend_service"]}
         for r in routes),
        key=lambda r: r["host"],
    )


class IAPGatewayInfo:
    """Deploys, updates and destroys one IAPGateway.

    status says what OFE is doing with it, cloud_state whether its resources
    may exist (as for clusters), and deployed_routes what its load balancer
    may route to.
    """

    def __init__(self, gateway):
        self.gateway = gateway
        self.gateway_dir = _base_dir(gateway)
        self.deployment_name = _deployment_name(gateway)

    # ------------------------------------------------------------ lifecycle

    def deploy(self):
        """Create the certificate, then route any existing apps."""
        with self._locked():
            deploying = False
            try:
                self._set_status("c")
                # Only the certificate is deployed here: the load balancer
                # is rendered as it is.
                self._render(self.gateway.deployed_routes)
                deploying = True
                self._gcluster("deploy", _CERTIFICATE)
                self._set_cloud_state("m")
                self._record_certificate_dns()
                self._set_status("r")
            except Exception:
                if deploying and self.gateway.cloud_state != "m":
                    # A failed deploy may still have created resources.
                    self._set_cloud_state("um")
                self._set_status("e")
                raise
        self.sync()

    def sync(self, exclude=None, only_remove=False):
        """Bring the load balancer's routes in line with the database.
        Returns whether the gateway is ready, so routes to the apps.

        exclude: a record whose routes to leave out (see sync_project).
        only_remove: add no route the load balancer does not have already,
        as before an app's deploy, whose new backend services do not exist
        yet.
        """
        with self._locked():
            deployed = _route_keys(self.gateway.deployed_routes)
            wanted = _route_keys(self.routes(exclude))
            if only_remove:
                wanted = [route for route in wanted if route in deployed]
            ready = self.gateway.status in ("r", "u")
            if wanted == deployed:
                return ready
            if not ready:
                removing = [r["host"] for r in deployed if r not in wanted]
                if removing:
                    raise GatewayNotReady(
                        f"{self.gateway} is "
                        f"{self.gateway.get_status_display().lower()}, and "
                        f"its load balancer may still route to "
                        f"{', '.join(removing)}, whose backend services "
                        "cannot be deleted while it does. Deploy the gateway "
                        "again from its page, then retry."
                    )
                logger.info("IAP gateway %s is not ready; not routing to "
                            "new apps", self.gateway)
                return False
            self._set_status("u")
            try:
                self._apply_routes(deployed, wanted)
            except Exception:
                self._set_status("e")
                raise
            self._set_status("r")
            return True

    def destroy(self):
        """Remove the load balancer and the certificate."""
        if self.routes(exclude=None):
            raise RuntimeError(
                "Remove every app routed through this IAP gateway (listed on "
                "its page) before destroying it."
            )
        with self._locked():
            try:
                self._set_status("t")
                self._set_cloud_state("dm")
                deployed = _route_keys(self.gateway.deployed_routes)
                # Rendered from the database, as its deployment folder may be
                # missing (a rebuilt server). The load balancer is destroyed
                # with the routes it has: a URL map with none is invalid.
                self._render(deployed)
                if deployed:
                    self._gcluster("destroy", _LB)
                    self._set_deployed_routes([])
                self._gcluster("destroy", _CERTIFICATE)
                self.gateway.certificate_dns_record = ""
                self.gateway.save(update_fields=["certificate_dns_record"])
                self._set_cloud_state("xm")
                self._set_status("d")
            except Exception:
                # Some resources may remain: Destroy is offered again.
                self._set_cloud_state("um")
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

    def _render(self, routes):
        """Write the blueprint, its load balancer routing routes, and
        `gcluster create` the deployment folder from it."""
        utils.write_credentials_file(self._credentials_file(),
                                     self.gateway.cloud_credential.detail)
        (self.gateway_dir / _BLUEPRINT).write_text(
            yaml.safe_dump(blueprint(self.gateway, routes), sort_keys=False),
            encoding="utf-8",
        )
        utils.run_gcluster(
            self.gateway_dir, "create", _BLUEPRINT, "-w",
            credentials_file=self._credentials_file(),
        )

    def _apply_routes(self, deployed, wanted):
        """Deploy the load balancer with the wanted routes, or destroy it
        if there are none."""
        if wanted:
            self._render(wanted)
            # A failed deploy may leave the earlier routes or these.
            self._set_deployed_routes(
                deployed + [route for route in wanted if route not in deployed]
            )
            self._gcluster("deploy", _LB)
        else:
            # Destroyed with the routes it has: a URL map with none is
            # invalid.
            self._render(deployed)
            self._gcluster("destroy", _LB)
        self._set_deployed_routes(wanted)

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
                logger.info("gcluster output:\n%s\n",
                            err.stdout.decode("utf-8", errors="replace"))
            raise

    def _record_certificate_dns(self):
        state = utils.get_terraform_state(
            self._deployment_dir() / _CERTIFICATE,
            {"GOOGLE_APPLICATION_CREDENTIALS": str(self._credentials_file())},
        )
        # The wildcard is the only domain, so there is one record.
        [record] = state["outputs"]["dns_records_gateway_certificate"]["value"]
        self.gateway.certificate_dns_record = json.dumps(record)
        self.gateway.save(update_fields=["certificate_dns_record"])

    def _set_status(self, status):
        self.gateway.status = status
        self.gateway.save(update_fields=["status"])

    def _set_cloud_state(self, cloud_state):
        self.gateway.cloud_state = cloud_state
        self.gateway.save(update_fields=["cloud_state"])

    def _set_deployed_routes(self, routes):
        self.gateway.deployed_routes = routes
        self.gateway.save(update_fields=["deployed_routes"])

    @contextmanager
    def _locked(self):
        """One render and gcluster run at a time in the gateway's folder
        (clusters starting and stopping at once each sync it), each starting
        from the record as the last one saved it."""
        self.gateway_dir.mkdir(parents=True, exist_ok=True)
        with (self.gateway_dir / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self.gateway.refresh_from_db()
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
