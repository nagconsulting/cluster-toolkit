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

"""The remote desktop gateway: one HTTPS load balancer behind Identity-Aware
Proxy per project, routing <cloud_id>-<target>.<domain> to each cluster's
desktop backend services.

The gateway is a Cluster Toolkit deployment with two groups, each deployed
with `gcluster deploy --only`. "certificate" holds the wildcard certificate
and is created once. "lb" holds the load balancer, whose URL map is rendered
from the database on every sync, so the routes never drift from the clusters
OFE knows about. A URL map needs a backend service, so the lb group is
destroyed while no cluster has a desktop.
"""

import fcntl
import json
import logging
import subprocess
from contextlib import contextmanager
from pathlib import Path

from django.template import engines as template_engines

from website.settings import SITE_NAME
from . import cloud_info
from . import utils
from ..models import Cluster

logger = logging.getLogger(__name__)

# A desktop is routable while its cluster's backend services exist.
_DEPLOYED_CLUSTER_STATES = ("i", "r", "re", "s")

def get_log_file(gateway) -> Path:
    """The gateway's gcluster.log, shown on the gateways page."""
    return _base_dir(gateway) / utils.GCLUSTER_LOG


def _base_dir(gateway) -> Path:
    return utils.load_config()["baseDir"] / "desktop_gateways" / f"gateway_{gateway.id}"


class DesktopGatewayInfo:
    """Deploys, updates and destroys one DesktopGateway."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.gateway_dir = _base_dir(gateway)
        self.deployment_name = f"ofe-desktops-{gateway.id}"

    @classmethod
    def for_cluster(cls, cluster):
        gateway = cluster.desktop_gateway()
        return cls(gateway) if gateway else None

    # ------------------------------------------------------------ lifecycle

    def deploy(self):
        """Create the certificate, then route any existing desktops."""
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

        Pass exclude when a cluster is about to be destroyed: its routes must
        go first, because a URL map that still names a backend service stops
        that backend service from being deleted.
        """
        if self.gateway.status not in ("r", "u"):
            logger.info("Desktop gateway %s is not ready; not syncing", self.gateway)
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
                "Disable or destroy every cluster desktop in this project "
                "before destroying its desktop gateway."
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
        """[{host, url, backend_service, cluster, target}] for every desktop
        the gateway serves."""
        project_id = self.gateway.project_id
        routes = []
        clusters = Cluster.objects.filter(
            cloud_state="m", status__in=_DEPLOYED_CLUSTER_STATES
        ).order_by("id")
        for cluster in clusters:
            if cluster == exclude or cluster.project_id != project_id:
                continue
            for target in cluster.desktop_targets():
                host = self.gateway.hostname(cluster, target)
                routes.append(
                    {
                        "host": host,
                        "url": f"https://{host}/vnc.html",
                        "backend_service": (
                            f"projects/{project_id}/global/backendServices/"
                            f"{cluster.desktop_backend_name(target)}"
                        ),
                        "cluster": cluster,
                        "target": target,
                    }
                )
        return routes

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
            "blueprint/desktop_gateway.yaml.j2"
        )
        blueprint = template.render(
            {
                "deployment_name": self.deployment_name,
                "project_id": self.gateway.project_id,
                "site_name": SITE_NAME,
                "state_bucket": utils.get_terraform_state_bucket(),
                "state_prefix": utils.terraform_state_prefix(
                    "desktop_gateway", self.gateway.id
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
        [record] = state["outputs"]["dns_records_desktop_certificate"]["value"]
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
