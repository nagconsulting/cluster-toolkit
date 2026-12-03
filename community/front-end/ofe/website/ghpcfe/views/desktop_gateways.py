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

"""Views for the remote desktop gateways"""

import logging

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views import generic
from django.views.generic.edit import CreateView, DeleteView

from ..cluster_manager import cloud_info
from ..cluster_manager.desktop_gateway import DesktopGatewayInfo, get_log_file
from ..forms import DesktopGatewayForm
from ..models import Credential, DesktopGateway
from ..permissions import SuperUserRequiredMixin
from .asyncview import BackendAsyncView
from .view_utils import LocalFile, StreamingFileView

logger = logging.getLogger(__name__)

# A gcluster command is running for the gateway in these states.
_BUSY = ("c", "u", "t")


class DesktopGatewayListView(SuperUserRequiredMixin, generic.ListView):
    """Each project's gateway, the DNS records it needs and its desktops"""

    model = DesktopGateway
    template_name = "desktop_gateway/list.html"

    def get_queryset(self):
        return DesktopGateway.objects.order_by("id")

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        gateways = []
        for gateway in context["object_list"]:
            info = DesktopGatewayInfo(gateway)
            deployed = gateway.status in ("r", "u")
            gateways.append({
                "gateway": gateway,
                "routes": info.routes() if gateway.status != "d" else [],
                "certificate": info.certificate_state() if deployed else None,
            })
        context["gateways"] = gateways
        context["loading"] = any(
            gateway.status in _BUSY for gateway in context["object_list"]
        )
        context["navtab"] = "desktop-gateway"
        return context


class DesktopGatewayLogView(SuperUserRequiredMixin, StreamingFileView):
    """The gateway's gcluster.log"""

    def get_file_info(self):
        gateway = get_object_or_404(DesktopGateway, pk=self.kwargs["pk"])
        return LocalFile(get_log_file(gateway))


class DesktopGatewayCreateView1(SuperUserRequiredMixin, generic.ListView):
    """First step of adding a gateway: choose the credential (and so the
    project) it is deployed with"""

    model = Credential
    template_name = "credential/select_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "desktop-gateway"
        return context

    def post(self, request):
        return HttpResponseRedirect(
            reverse(
                "desktop-gateway-create2",
                kwargs={"credential": request.POST["credential"]},
            )
        )


class DesktopGatewayCreateView2(SuperUserRequiredMixin, CreateView):
    """Second step: the domain and a reserved address in the credential's
    project; saving deploys the gateway"""

    form_class = DesktopGatewayForm
    template_name = "desktop_gateway/create_form.html"

    def get_initial(self):
        try:
            addresses = cloud_info.get_gcp_global_addresses(
                self.cloud_credential.detail
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Could not list global addresses for credential %s",
                self.cloud_credential.name,
                exc_info=True,
            )
            addresses = []
        return {"cloud_credential": self.cloud_credential, "addresses": addresses}

    def get(self, request, *args, **kwargs):
        self.cloud_credential = get_object_or_404(
            Credential, pk=kwargs["credential"]
        )
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.cloud_credential = get_object_or_404(
            Credential, pk=request.POST["cloud_credential"]
        )
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        self.object = form.save(commit=False)
        # A global load balancer: there is no region to choose.
        self.object.cloud_region = "global"
        self.object.save()
        return HttpResponseRedirect(
            reverse("backend-desktop-gateway-deploy", kwargs={"pk": self.object.pk})
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "desktop-gateway"
        return context


class DesktopGatewayDeleteView(SuperUserRequiredMixin, DeleteView):
    """Delete the record of a gateway that has nothing in the cloud"""

    model = DesktopGateway
    template_name = "desktop_gateway/check_delete.html"

    def form_valid(self, form):
        if self.object.status not in ("n", "d"):
            messages.error(
                self.request,
                "Cannot delete - destroy the gateway first.",
            )
            return HttpResponseRedirect(reverse("desktop-gateways"))
        messages.success(self.request, f"{self.object} deleted.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("desktop-gateways")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "desktop-gateway"
        return context


class DesktopGatewayDestroyView(SuperUserRequiredMixin, generic.DetailView):
    """Confirm destroying a gateway"""

    model = DesktopGateway
    template_name = "desktop_gateway/check_destroy.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["routes"] = DesktopGatewayInfo(self.object).routes()
        context["navtab"] = "desktop-gateway"
        return context


class BackendDeployDesktopGateway(BackendAsyncView):
    """Create the certificate and route any existing desktops"""

    @sync_to_async
    def get_orm(self, gateway_id):
        gateway = DesktopGateway.objects.get(pk=gateway_id)
        if gateway.status in _BUSY + ("d",):
            messages.add_message(
                self.request,
                messages.ERROR,
                f"Cannot deploy - the gateway is {gateway.get_status_display().lower()}.",
            )
            return None
        gateway.status = "c"
        gateway.save(update_fields=["status"])
        return (gateway,)

    def cmd(self, unused_task_id, unused_token, gateway):
        DesktopGatewayInfo(gateway).deploy()

    async def get(self, request, pk):
        """this will invoke the background tasks and return immediately"""
        # Mixins don't yet work with Async views
        if not await sync_to_async(lambda: request.user.is_authenticated)():
            return redirect_to_login(request.get_full_path)
        await self.test_user_is_cluster_admin(request.user)

        args = await self.get_orm(pk)
        if args:
            await self.create_task("Deploy desktop gateway", *args)
        return HttpResponseRedirect(reverse("desktop-gateways"))


class BackendDestroyDesktopGateway(BackendAsyncView):
    """Remove the load balancer and certificate, once no desktop needs them"""

    @sync_to_async
    def get_orm(self, gateway_id):
        gateway = DesktopGateway.objects.get(pk=gateway_id)
        if gateway.status in _BUSY + ("d",):
            messages.add_message(
                self.request,
                messages.ERROR,
                f"Cannot destroy - the gateway is {gateway.get_status_display().lower()}.",
            )
            return None
        if DesktopGatewayInfo(gateway).routes():
            messages.add_message(
                self.request,
                messages.ERROR,
                "Cannot destroy - clusters in this project still serve "
                "desktops through it.",
            )
            return None
        gateway.status = "t"
        gateway.save(update_fields=["status"])
        return (gateway,)

    def cmd(self, unused_task_id, unused_token, gateway):
        DesktopGatewayInfo(gateway).destroy()

    async def post(self, request, pk):
        """this will invoke the background tasks and return immediately"""
        # Mixins don't yet work with Async views
        if not await sync_to_async(lambda: request.user.is_authenticated)():
            return redirect_to_login(request.get_full_path)
        await self.test_user_is_cluster_admin(request.user)

        args = await self.get_orm(pk)
        if args:
            await self.create_task("Destroy desktop gateway", *args)
        return HttpResponseRedirect(reverse("desktop-gateways"))
