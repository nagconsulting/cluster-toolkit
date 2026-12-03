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
"""The remote desktop gateway is a gcluster deployment like any other.

Its two groups are deployed and destroyed with `gcluster --only`, never with
Terraform directly, and its views follow the front end's conventions: pages
for superusers, backend actions for cluster admins, destroy by POST from a
confirmation page.

Like test_post_apply_state.py, these tests import no Django:
desktop_gateway.py is loaded by path with its Django-dependent imports stubbed.
"""

import ast
import importlib.util
import json
import re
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

DEPLOYMENT = "ofe-desktops-3"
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


def _load_desktop_gateway(utils, engines):
    manager = _package("ofe_stub.cluster_manager")
    manager.utils = utils
    manager.cloud_info = mock.MagicMock()
    stubs = {
        "ofe_stub": _package("ofe_stub"),
        "ofe_stub.cluster_manager": manager,
        "ofe_stub.cluster_manager.utils": utils,
        "ofe_stub.cluster_manager.cloud_info": manager.cloud_info,
        "ofe_stub.models": _module("ofe_stub.models", Cluster=mock.MagicMock()),
        "django": _package("django"),
        "django.template": _module("django.template", engines=engines),
        "django.utils": _module("django.utils", timezone=mock.MagicMock()),
        "website": _package("website"),
        "website.settings": _module("website.settings", SITE_NAME="test-site"),
    }
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "ofe_stub.cluster_manager.desktop_gateway",
            CLUSTER_MANAGER / "desktop_gateway.py",
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return module


class _Gateway:
    """Stands in for a DesktopGateway row; records which fields were saved."""

    def __init__(self, **fields):
        self.id = 3
        self.status = "n"
        self.load_balancer_deployed = False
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


class LifecycleTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.utils = mock.MagicMock()
        self.utils.GCLUSTER_LOG = "gcluster.log"
        self.utils.load_config.return_value = {"baseDir": Path(self.tmp.name)}
        self.utils.get_terraform_state_bucket.return_value = "state-bucket"
        self.utils.terraform_state_prefix.return_value = (
            "ns/desktop_gateways/gateway_3"
        )
        self.utils.get_terraform_state.return_value = {
            "outputs": {
                "dns_records_desktop_certificate": {"value": [CERT_RECORD]}
            }
        }
        self.engines = mock.MagicMock()
        self.engines["django"].get_template.return_value.render.return_value = (
            "blueprint_name: x\n"
        )
        self.module = _load_desktop_gateway(self.utils, self.engines)

    def _info(self, routes=(), **fields):
        gateway = _Gateway(**fields)
        info = self.module.DesktopGatewayInfo(gateway)
        patcher = mock.patch.object(
            self.module.DesktopGatewayInfo, "routes", return_value=list(routes)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return info, gateway

    def _gcluster_calls(self):
        return [call.args[1:] for call in self.utils.run_gcluster.call_args_list]

    ROUTE = {"host": "c1-login.d.example.com",
             "backend_service": "projects/proj/global/backendServices/c1-login-desktop"}

    def test_deploy_creates_the_certificate_then_routes_desktops(self):
        info, gateway = self._info(routes=[self.ROUTE])
        info.deploy()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("deploy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
            ("create", "gateway.yaml", "-w"),
            ("deploy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
        ])
        self.assertEqual(gateway.status, "r")
        self.assertTrue(gateway.load_balancer_deployed)
        self.assertEqual(json.loads(gateway.certificate_dns_record), CERT_RECORD)
        # Read from the certificate group's state, as the credential.
        state_dir, env = self.utils.get_terraform_state.call_args.args
        self.assertEqual(state_dir.parts[-2:], (DEPLOYMENT, "certificate"))
        self.assertTrue(env["GOOGLE_APPLICATION_CREDENTIALS"].endswith(
            "cloud_credentials"))

    def test_every_gcluster_run_uses_the_gateway_credential(self):
        info, _ = self._info(routes=[self.ROUTE])
        info.deploy()
        for call in self.utils.run_gcluster.call_args_list:
            self.assertEqual(
                call.kwargs["credentials_file"],
                info.gateway_dir / "cloud_credentials",
            )
        creds = info.gateway_dir / "cloud_credentials"
        self.assertEqual(creds.stat().st_mode & 0o777, 0o600)

    def test_blueprint_is_rendered_with_its_state_backend(self):
        info, _ = self._info(routes=[self.ROUTE])
        info.deploy()
        context = self.engines["django"].get_template.return_value \
            .render.call_args.args[0]
        self.assertEqual(context["state_bucket"], "state-bucket")
        self.assertEqual(context["state_prefix"], "ns/desktop_gateways/gateway_3")
        self.utils.terraform_state_prefix.assert_called_with("desktop_gateway", 3)
        self.assertEqual(context["routes"], [self.ROUTE])

    def test_sync_without_routes_destroys_a_deployed_load_balancer(self):
        info, gateway = self._info(status="r", load_balancer_deployed=True)
        info.sync()
        self.assertEqual(self._gcluster_calls(), [
            ("destroy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
        ])
        self.assertFalse(gateway.load_balancer_deployed)
        self.assertEqual(gateway.status, "r")

    def test_sync_without_routes_or_load_balancer_runs_nothing(self):
        info, gateway = self._info(status="r")
        info.sync()
        self.assertEqual(self._gcluster_calls(), [])
        self.assertEqual(gateway.status, "r")

    def test_sync_waits_for_a_ready_gateway(self):
        for status in ("n", "c", "t", "e", "d"):
            with self.subTest(status=status):
                self.utils.run_gcluster.reset_mock()
                info, gateway = self._info(routes=[self.ROUTE], status=status)
                info.sync()
                self.assertEqual(self._gcluster_calls(), [])
                self.assertEqual(gateway.status, status)

    def test_failed_load_balancer_deploy_still_counts_as_deployed(self):
        # A failed deploy may have created resources: a later sync or
        # destroy must still try to remove them.
        info, gateway = self._info(routes=[self.ROUTE], status="r")

        def run(_dir, command, *args, **_kwargs):
            if command == "deploy":
                raise subprocess.CalledProcessError(1, "gcluster", output=b"boom")
        self.utils.run_gcluster.side_effect = run
        with self.assertRaises(subprocess.CalledProcessError):
            info.sync()
        self.assertTrue(gateway.load_balancer_deployed)
        self.assertEqual(gateway.status, "e")

    def test_failed_certificate_deploy_marks_the_gateway_failed(self):
        info, gateway = self._info()
        self.utils.run_gcluster.side_effect = [
            None, subprocess.CalledProcessError(1, "gcluster")]
        with self.assertRaises(subprocess.CalledProcessError):
            info.deploy()
        self.assertEqual(gateway.status, "e")
        self.assertEqual(gateway.certificate_dns_record, "")

    def test_destroy_refuses_while_desktops_are_routed(self):
        info, gateway = self._info(routes=[self.ROUTE], status="r")
        with self.assertRaises(RuntimeError):
            info.destroy()
        self.assertEqual(self._gcluster_calls(), [])
        self.assertEqual(gateway.status, "r")

    def test_destroy_removes_the_load_balancer_then_the_certificate(self):
        info, gateway = self._info(
            status="r", load_balancer_deployed=True,
            certificate_dns_record=json.dumps(CERT_RECORD),
        )
        (info.gateway_dir / DEPLOYMENT).mkdir(parents=True)
        info.destroy()
        self.assertEqual(self._gcluster_calls(), [
            ("destroy", DEPLOYMENT, "--only", "lb", "--auto-approve"),
            ("destroy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
        ])
        self.assertEqual(gateway.status, "d")
        self.assertEqual(gateway.certificate_dns_record, "")
        self.assertIn(("certificate_dns_record",), gateway.saved)

    def test_destroy_renders_a_deployment_that_was_never_created(self):
        info, _ = self._info(status="e")
        info.destroy()
        self.assertEqual(self._gcluster_calls(), [
            ("create", "gateway.yaml", "-w"),
            ("destroy", DEPLOYMENT, "--only", "certificate", "--auto-approve"),
        ])


class GclusterOnlyTests(unittest.TestCase):
    """Nothing about the gateway runs Terraform itself or bypasses checks."""

    def test_no_direct_terraform_or_weakened_validation(self):
        text = (CLUSTER_MANAGER / "desktop_gateway.py").read_text()
        for banned in ("run_terraform", "validation-level", "terraform.tfstate",
                       "/opt/gcluster"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, text)

    def test_front_end_never_grants_itself_roles(self):
        # The roles gateways need are granted to the credential up front, by
        # script/service_account.sh, like every other role.
        self.assertNotIn("setIamPolicy",
                         (CLUSTER_MANAGER / "cloud_info.py").read_text())
        roles = (OFE_DIR / "script" / "service_account.sh").read_text()
        for role in ("certificatemanager.editor", "iap.admin"):
            with self.subTest(role=role):
                self.assertIn(f"'{role}'", roles)


class ViewConventionTests(unittest.TestCase):
    """Superuser pages; cluster-admin backend actions; destroy by POST."""

    VIEWS = GHPCFE / "views" / "desktop_gateways.py"
    TEMPLATES = GHPCFE / "templates" / "desktop_gateway"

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
            ["BackendDeployDesktopGateway", "BackendDestroyDesktopGateway"],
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
                     if c.name == "BackendDestroyDesktopGateway"]
        methods = self._methods(destroy)
        self.assertIn("post", methods)
        self.assertNotIn("get", methods)

    def test_destroy_is_confirmed_on_its_own_page(self):
        page = (self.TEMPLATES / "check_destroy.html").read_text()
        self.assertRegex(
            page,
            r'<form method="post" action="\{% url \'backend-desktop-gateway-destroy\'',
        )
        listing = (self.TEMPLATES / "list.html").read_text()
        self.assertIn("{% url 'desktop-gateway-destroy' gateway.id %}", listing)
        self.assertNotIn("backend-desktop-gateway-destroy", listing)

    def test_every_post_form_carries_a_csrf_token(self):
        for template in sorted(self.TEMPLATES.glob("*.html")):
            text = template.read_text()
            for form in re.findall(r"<form[^>]*>.*?</form>", text, re.S):
                if 'method="post"' in form:
                    with self.subTest(template=template.name):
                        self.assertIn("{% csrf_token %}", form)


if __name__ == "__main__":
    unittest.main()
