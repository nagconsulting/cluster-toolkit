# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The IAP gateway: its two gcluster groups are deployed and
destroyed in the right order, only when its routes change, and never leave
a cluster's backend services routed while they are deleted; its views
follow the front end's access conventions.

Like test_post_apply_state.py, these tests import no Django:
iap_gateway.py is loaded by path with its Django-dependent imports stubbed.
"""

import ast
import importlib.util
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

OFE_DIR = Path(__file__).resolve().parents[3]
GHPCFE = OFE_DIR / "website" / "ghpcfe"
CLUSTER_MANAGER = GHPCFE / "cluster_manager"

DEPLOYMENT = "ofe-iap-3"
CERT_RECORD = {"name": "_acme-challenge.d.example.com.", "type": "CNAME",
               "data": "abc.authorize.certificatemanager.goog."}


def _module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _package(name):
    package = _module(name)
    package.__path__ = []
    return package


def _load_iap_gateway(utils):
    manager = _package("ofe_stub.cluster_manager")
    manager.utils = utils
    manager.cloud_info = mock.MagicMock()
    stubs = {
        "ofe_stub": _package("ofe_stub"),
        "ofe_stub.cluster_manager": manager,
        "ofe_stub.cluster_manager.utils": utils,
        "ofe_stub.cluster_manager.cloud_info": manager.cloud_info,
        "ofe_stub.models": _module("ofe_stub.models", Cluster=mock.MagicMock(),
                                   IAPGateway=mock.MagicMock()),
        "django": _package("django"),
        "django.urls": _module("django.urls", reverse=mock.MagicMock()),
        "website": _package("website"),
        "website.settings": _module("website.settings", SITE_NAME="test-site"),
    }
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "ofe_stub.cluster_manager.iap_gateway",
            CLUSTER_MANAGER / "iap_gateway.py",
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


class _Gateway:
    """Stands in for an IAPGateway row; records which fields were saved."""

    def __init__(self, **fields):
        self.id = 3
        self.status = "n"
        self.cloud_state = "nm"
        self.deployed_routes = []
        self.certificate_dns_record = ""
        self.domain = "d.example.com"
        self.address = "203.0.113.10"
        self.project_id = "proj"
        self.cloud_credential = types.SimpleNamespace(
            detail='{"project_id": "proj"}'
        )
        self.__dict__.update(fields)
        self.saved = []
        self.statuses = []

    def save(self, update_fields=None):
        self.saved.append(tuple(update_fields or ()))
        if "status" in (update_fields or ()):
            self.statuses.append(self.status)

    def refresh_from_db(self):
        pass

    def get_status_display(self):
        return {"r": "Ready", "e": "Deployment failed"}.get(self.status,
                                                            self.status)

    def hostname(self, name):
        return f"{name}.{self.domain}"

    def dns_records(self):
        return [{"name": f"*.{self.domain}.", "type": "A", "data": self.address},
                CERT_RECORD]


class LifecycleTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.utils = mock.MagicMock()
        self.utils.GCLUSTER_LOG = "gcluster.log"
        self.utils.load_config.return_value = {"baseDir": Path(self.tmp.name)}
        self.utils.get_terraform_state_bucket.return_value = "state-bucket"
        self.utils.terraform_state_prefix.return_value = (
            "ns/iap_gateways/gateway_3"
        )
        self.utils.get_terraform_state.return_value = {
            "outputs": {
                "dns_records_gateway_certificate": {"value": [CERT_RECORD]}
            }
        }
        self.module = _load_iap_gateway(self.utils)

    def _info(self, routes=(), **fields):
        gateway = _Gateway(**fields)
        info = self.module.IAPGatewayInfo(gateway)
        patcher = mock.patch.object(
            self.module.IAPGatewayInfo, "routes", return_value=list(routes)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return info, gateway

    def _gcluster_calls(self):
        return [call.args[1:] for call in self.utils.run_gcluster.call_args_list]

    ROUTE = {"host": "c1-login.d.example.com",
             "backend_service": "projects/proj/global/backendServices/c1-login-desktop"}

    OTHER = {"host": "c2-viz.d.example.com",
             "backend_service": "projects/proj/global/backendServices/c2-viz-desktop"}

    def _rendered_routes(self):
        """The load balancer routes of each blueprint written, in order."""
        return [
            [r["host"] for r in blueprint["deployment_groups"][1]["modules"][0]
             ["settings"]["routes"]]
            for blueprint in self.rendered
        ]

    def setUp_render_capture(self):
        self.rendered = []
        real_blueprint = self.module.blueprint

        def capture(gateway, routes):
            result = real_blueprint(gateway, routes)
            self.rendered.append(result)
            return result
        patcher = mock.patch.object(self.module, "blueprint", side_effect=capture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fail(self, failing_command):
        def run(_dir, command, *args, **_kwargs):
            if command == failing_command:
                raise subprocess.CalledProcessError(1, "gcluster", output=b"boom")
        self.utils.run_gcluster.side_effect = run

    def test_deploy_creates_the_certificate_then_routes_apps(self):
        info, gateway = self._info(routes=[self.ROUTE])
        info.deploy()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("deploy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
            ("create", "gateway.yaml", "-w"),
            ("deploy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
        ])
        self.assertEqual(gateway.status, "r")
        self.assertEqual(gateway.cloud_state, "m")
        self.assertEqual(gateway.deployed_routes, [self.ROUTE])
        self.assertEqual(json.loads(gateway.certificate_dns_record), CERT_RECORD)
        # Read from the certificate group's state, as the credential.
        state_dir, env = self.utils.get_terraform_state.call_args.args
        self.assertEqual(state_dir.parts[-2:], (DEPLOYMENT, "certificate"))
        self.assertTrue(env["GOOGLE_APPLICATION_CREDENTIALS"].endswith(
            "cloud_credentials"))

    def test_failed_certificate_deploy_may_have_created_it(self):
        info, gateway = self._info()
        self._fail("deploy")
        with self.assertRaises(subprocess.CalledProcessError):
            info.deploy()
        self.assertEqual((gateway.status, gateway.cloud_state), ("e", "um"))

    def test_failed_render_created_nothing(self):
        info, gateway = self._info()
        self._fail("create")
        with self.assertRaises(subprocess.CalledProcessError):
            info.deploy()
        self.assertEqual((gateway.status, gateway.cloud_state), ("e", "nm"))

    def test_sync_with_unchanged_routes_runs_nothing(self):
        info, gateway = self._info(routes=[self.ROUTE], status="r",
                                   deployed_routes=[self.ROUTE])
        self.assertTrue(info.sync())
        self.assertEqual(self._gcluster_calls(), [])
        self.assertEqual(gateway.statuses, [])

    def test_sync_without_routes_destroys_the_load_balancer_as_deployed(self):
        self.setUp_render_capture()
        info, gateway = self._info(status="r", deployed_routes=[self.ROUTE])
        info.sync()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("destroy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
        ])
        # Rendered with the routes it has: a URL map with none is invalid.
        self.assertEqual(self._rendered_routes(), [[self.ROUTE["host"]]])
        self.assertEqual(gateway.deployed_routes, [])
        self.assertEqual(gateway.status, "r")

    def test_failed_load_balancer_deploy_keeps_both_sets_of_routes(self):
        # A failed deploy may leave either set: a later sync or destroy must
        # still treat both as routed.
        info, gateway = self._info(routes=[self.ROUTE], status="r",
                                   deployed_routes=[self.OTHER])
        self._fail("deploy")
        with self.assertRaises(subprocess.CalledProcessError):
            info.sync()
        self.assertEqual(gateway.deployed_routes, [self.OTHER, self.ROUTE])
        self.assertEqual(gateway.status, "e")

    def test_only_remove_adds_no_route(self):
        # Before an app's deploy: routes to its new backend services wait
        # until they exist; those it drops go now.
        self.setUp_render_capture()
        info, gateway = self._info(routes=[self.ROUTE, self.OTHER], status="r",
                                   deployed_routes=[self.ROUTE])
        self.assertTrue(info.sync(only_remove=True))
        self.assertEqual(self._gcluster_calls(), [])

        info, gateway = self._info(routes=[self.OTHER], status="r",
                                   deployed_routes=[self.ROUTE])
        info.sync(only_remove=True)
        self.assertEqual(self._gcluster_calls()[-1],
                         ("destroy", DEPLOYMENT, "--only", "lb", "--auto-approve"))
        self.assertEqual(gateway.deployed_routes, [])

    def test_failed_gateway_still_routing_refuses_to_unroute(self):
        info, gateway = self._info(status="e", deployed_routes=[self.ROUTE])
        with self.assertRaises(self.module.GatewayNotReady) as raised:
            info.sync(only_remove=True)
        self.assertIn(self.ROUTE["host"], str(raised.exception))
        self.assertIn("Deploy the gateway again", str(raised.exception))
        self.assertEqual(self._gcluster_calls(), [])
        self.assertEqual(gateway.status, "e")

    def test_failed_gateway_not_routing_lets_the_app_go(self):
        info, gateway = self._info(status="e", deployed_routes=[self.OTHER],
                                   routes=[self.OTHER])
        self.assertFalse(info.sync(only_remove=True))
        self.assertEqual(self._gcluster_calls(), [])

    def test_failed_gateway_adds_no_route(self):
        info, gateway = self._info(status="e", routes=[self.ROUTE])
        self.assertFalse(info.sync())
        self.assertEqual(self._gcluster_calls(), [])

    def test_destroy_refuses_while_apps_are_routed(self):
        info, gateway = self._info(routes=[self.ROUTE], status="r")
        with self.assertRaises(RuntimeError):
            info.destroy()
        self.assertEqual(self._gcluster_calls(), [])
        self.assertEqual(gateway.status, "r")

    def test_destroy_renders_the_deployed_routes_then_removes_both(self):
        # Rendered from the database, so it works without the deployment
        # folder (a rebuilt server) and with routes the URL map accepts.
        self.setUp_render_capture()
        info, gateway = self._info(
            status="e", cloud_state="m", deployed_routes=[self.ROUTE],
            certificate_dns_record=json.dumps(CERT_RECORD),
        )
        info.destroy()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("destroy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
            ("destroy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
        ])
        self.assertEqual(self._rendered_routes(), [[self.ROUTE["host"]]])
        self.assertEqual((gateway.status, gateway.cloud_state), ("d", "xm"))
        self.assertEqual(gateway.deployed_routes, [])
        self.assertEqual(gateway.certificate_dns_record, "")
        self.assertIn(("certificate_dns_record",), gateway.saved)

    def test_destroy_without_load_balancer_removes_the_certificate(self):
        info, gateway = self._info(status="r", cloud_state="m")
        info.destroy()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("destroy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
        ])

    def test_failed_destroy_offers_destroy_again(self):
        info, gateway = self._info(status="r", cloud_state="m")
        self._fail("destroy")
        with self.assertRaises(subprocess.CalledProcessError):
            info.destroy()
        self.assertEqual((gateway.status, gateway.cloud_state), ("e", "um"))

    def test_credentials_are_written_owner_only_by_utils(self):
        info, gateway = self._info(status="r", cloud_state="m")
        info.destroy()
        path, detail = self.utils.write_credentials_file.call_args.args
        self.assertEqual(path.name, "cloud_credentials")
        self.assertEqual(detail, gateway.cloud_credential.detail)


class BlueprintTests(unittest.TestCase):
    """The blueprint OFE writes: two Terraform groups, each deployed on its
    own (`gcluster deploy --only`), so each with its own state object."""

    def setUp(self):
        utils = mock.MagicMock()
        utils.get_terraform_state_bucket.return_value = "state-bucket"
        utils.terraform_state_prefix.return_value = "ns/iap_gateways/gateway_3"
        self.module = _load_iap_gateway(utils)
        self.utils = utils

    def test_each_group_has_its_own_prefix(self):
        bp = self.module.blueprint(_Gateway(), [])
        self.assertNotIn("terraform_backend_defaults", bp)
        self.assertEqual([g["group"] for g in bp["deployment_groups"]],
                         ["certificate", "lb"])
        for group in bp["deployment_groups"]:
            with self.subTest(group=group["group"]):
                self.assertEqual(group["terraform_backend"], {
                    "type": "gcs",
                    "configuration": {
                        "bucket": "state-bucket",
                        "prefix": f"ns/iap_gateways/gateway_3/{group['group']}",
                    },
                })
        self.utils.terraform_state_prefix.assert_called_with("iap_gateway", 3)

    def test_settings_come_from_the_record_and_routes(self):
        route = {"host": "c1-login.d.example.com",
                 "backend_service": "projects/proj/global/backendServices/x",
                 "title": "shown on the page only"}
        bp = self.module.blueprint(_Gateway(), [route])
        self.assertEqual(bp["vars"]["project_id"], "proj")
        cert = bp["deployment_groups"][0]["modules"][0]["settings"]
        self.assertEqual(cert, {"name": DEPLOYMENT, "domains": ["*.d.example.com"]})
        lb = bp["deployment_groups"][1]["modules"][0]["settings"]
        self.assertEqual(lb["address"], "203.0.113.10")
        self.assertEqual(lb["certificate_map"],
                         f"projects/proj/locations/global/certificateMaps/{DEPLOYMENT}")
        self.assertEqual(lb["routes"], [{"host": route["host"],
                                         "backend_service": route["backend_service"]}])

    def test_serialises_as_yaml(self):
        import yaml  # pylint: disable=import-outside-toplevel
        bp = self.module.blueprint(_Gateway(), [])
        self.assertEqual(yaml.safe_load(yaml.safe_dump(bp)), bp)


class RoutesAndDnsTests(unittest.TestCase):
    """Routes come from every source in ROUTE_SOURCES; DNS is checked as
    public resolvers see it."""

    def setUp(self):
        utils = mock.MagicMock()
        utils.load_config.return_value = {"baseDir": Path("/nonexistent")}
        self.module = _load_iap_gateway(utils)
        self.gateway = _Gateway(status="r")

    def _route(self, name, resource):
        return self.module.Route(name=name, backend_service=f"{name}-be", title=name,
                                 resource=resource, link=f"/{name}", path="/app")

    def test_routes_from_every_source_except_the_excluded_record(self):
        cluster, other = object(), object()
        sources = (lambda project: [self._route("c1-login", cluster)],
                   lambda project: [self._route("metrics", other)])
        with mock.patch.object(self.module, "ROUTE_SOURCES", sources):
            info = self.module.IAPGatewayInfo(self.gateway)
            routes = info.routes()
            self.assertEqual([r["host"] for r in routes],
                             ["c1-login.d.example.com", "metrics.d.example.com"])
            self.assertEqual(routes[1]["url"], "https://metrics.d.example.com/app")
            self.assertEqual(routes[1]["backend_service"],
                             "projects/proj/global/backendServices/metrics-be")
            self.assertEqual([r["host"] for r in info.routes(exclude=cluster)],
                             ["metrics.d.example.com"])

    def test_dns_status_compares_public_answers(self):
        answers = {("ofe-check.d.example.com", "A"): ["198.51.100.9"],
                   ("_acme-challenge.d.example.com", "CNAME"): [CERT_RECORD["data"].rstrip(".")]}
        self.module.cloud_info.get_public_dns_records.side_effect = (
            lambda name, kind: answers[(name, kind)])
        records = self.module.IAPGatewayInfo(self.gateway).dns_status()
        self.assertEqual([(r["state"], r["found"]) for r in records], [
            ("outdated", ["198.51.100.9"]),
            ("ok", [CERT_RECORD["data"].rstrip(".")]),
        ])


class ViewConventionTests(unittest.TestCase):
    """Superuser pages; cluster-admin backend actions; destroy only by POST
    (CSRF-protected)."""

    VIEWS = GHPCFE / "views" / "iap_gateways.py"

    def _classes(self):
        tree = ast.parse(self.VIEWS.read_text())
        return [node for node in tree.body if isinstance(node, ast.ClassDef)]

    @staticmethod
    def _bases(cls):
        return [base.id for base in cls.bases if isinstance(base, ast.Name)]

    @staticmethod
    def _methods(cls):
        return {node.name: node for node in cls.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def test_pages_require_a_superuser(self):
        pages = [c for c in self._classes()
                 if "BackendAsyncView" not in self._bases(c)]
        self.assertTrue(pages)
        for cls in pages:
            with self.subTest(view=cls.name):
                self.assertEqual(self._bases(cls)[0], "SuperUserRequiredMixin")

    def test_backend_actions_require_a_cluster_admin(self):
        backends = [c for c in self._classes()
                    if "BackendAsyncView" in self._bases(c)]
        self.assertEqual(
            sorted(c.name for c in backends),
            ["BackendDeployIAPGateway", "BackendDestroyIAPGateway"],
        )
        for cls in backends:
            for name in ("get", "post"):
                method = self._methods(cls).get(name)
                if method is None:
                    continue
                with self.subTest(view=cls.name, method=name):
                    source = ast.unparse(method)
                    self.assertIn("is_authenticated", source)
                    self.assertIn("redirect_to_login", source)
                    self.assertIn("self.test_user_is_cluster_admin(", source)

    def test_destroy_is_post_only(self):
        [destroy] = [c for c in self._classes()
                     if c.name == "BackendDestroyIAPGateway"]
        methods = self._methods(destroy)
        self.assertIn("post", methods)
        self.assertNotIn("get", methods)


class DesktopStateTests(unittest.TestCase):
    """desktop_states: a desktop is ready only once its backend service's
    health check passes, and "starting" rather than "unhealthy" while its
    host may still be installing it."""

    VM = "https://www.googleapis.com/compute/v1/projects/proj/zones/z/instances/vm"

    def setUp(self):
        self.module = _load_iap_gateway(mock.MagicMock())
        self.cloud = self.module.cloud_info
        self.cloud.get_instance_last_start.return_value = None

    def _states(self, health, status="r", started_seconds_ago=None):
        if isinstance(health, Exception):
            self.cloud.get_backend_health.side_effect = health
        else:
            self.cloud.get_backend_health.return_value = health
        if started_seconds_ago is not None:
            started = (self.module.datetime.now(self.module.timezone.utc)
                       - self.module.timedelta(seconds=started_seconds_ago))
            self.cloud.get_instance_last_start.return_value = started.isoformat()
        cluster = types.SimpleNamespace(
            status=status, cloud_id="c-1",
            cloud_credential=types.SimpleNamespace(detail="{}"),
            desktop_targets=lambda: ["viz"],
            desktop_backend_name=lambda target: f"c-1-{target}-desktop",
        )
        return self.module.desktop_states(cluster)["viz"]

    def test_healthy_endpoint_is_ready(self):
        self.assertEqual(
            self._states([(self.VM, "UNHEALTHY"), (self.VM, "HEALTHY")]), "ready")

    def test_unchecked_endpoints_are_starting(self):
        self.assertEqual(self._states([]), "starting")

    def test_unhealthy_soon_after_boot_is_starting(self):
        self.assertEqual(
            self._states([(self.VM, "UNHEALTHY")], started_seconds_ago=60),
            "starting")

    def test_unhealthy_long_after_boot_is_unhealthy(self):
        self.assertEqual(
            self._states([(self.VM, "UNHEALTHY")],
                         started_seconds_ago=self.module.DESKTOP_INSTALL_SECONDS + 60),
            "unhealthy")

    def test_missing_backend_is_starting_only_while_deploying(self):
        self.assertEqual(self._states(None, status="i"), "starting")
        self.assertEqual(self._states(None, status="r"), "unhealthy")

    def test_unreadable_health_is_unknown(self):
        self.assertEqual(self._states(RuntimeError("403")), "unknown")


class RouteStateTests(unittest.TestCase):
    """route_states: every route's backend_state, keyed by host, with each
    route's own install window and deploying flag."""

    VM = DesktopStateTests.VM

    def setUp(self):
        utils = mock.MagicMock()
        utils.load_config.return_value = {"baseDir": Path("/nonexistent")}
        self.module = _load_iap_gateway(utils)
        self.cloud = self.module.cloud_info
        self.cloud.get_instance_last_start.return_value = (
            self.module.datetime.now(self.module.timezone.utc).isoformat())

    def _route_states(self, health, gateway_status="r", **route):
        self.cloud.get_backend_health.side_effect = lambda creds, be: health[be]
        routes = [self.module.Route(name=name, backend_service=f"{name}-be",
                                    title=name, resource=object(), link="/",
                                    **route)
                  for name in sorted({be[:-3] for be in health})]
        with mock.patch.object(self.module, "ROUTE_SOURCES",
                               (lambda project: routes,)):
            info = self.module.IAPGatewayInfo(_Gateway(status=gateway_status))
            return info.route_states()

    def test_counts_healthy_endpoints_per_host(self):
        states = self._route_states({
            "a-be": [(self.VM, "HEALTHY"), (self.VM, "UNHEALTHY")],
            "b-be": [(self.VM, "UNHEALTHY")],
        })
        self.assertEqual(states["a.d.example.com"],
                         {"state": "ready", "healthy": 1, "total": 2})
        # No install window: unhealthy at once, however recently it started.
        self.assertEqual(states["b.d.example.com"]["state"], "unhealthy")

    def test_install_window_applies_per_route(self):
        states = self._route_states({"a-be": [(self.VM, "UNHEALTHY")]},
                                    install_seconds=1800)
        self.assertEqual(states["a.d.example.com"]["state"], "starting")

    def test_missing_backend_is_starting_while_routes_update(self):
        self.assertEqual(
            self._route_states({"a-be": None})["a.d.example.com"]["state"],
            "unhealthy")
        self.assertEqual(
            self._route_states({"a-be": None}, gateway_status="u")
            ["a.d.example.com"]["state"], "starting")
        self.assertEqual(
            self._route_states({"a-be": None}, deploying=True)
            ["a.d.example.com"]["state"], "starting")


if __name__ == "__main__":
    unittest.main()
