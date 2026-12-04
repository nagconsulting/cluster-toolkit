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

"""Views for the IAP gateways"""

import logging

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views import generic
from django.views.generic.edit import CreateView, DeleteView

from ..cluster_manager import cloud_info
from ..cluster_manager.iap_gateway import IAPGatewayInfo, get_log_file
from ..forms import IAPGatewayForm
from ..models import Credential, IAPGateway
from ..permissions import SuperUserRequiredMixin
from .asyncview import BackendAsyncView
from .view_utils import LocalFile, StreamingFileView

logger = logging.getLogger(__name__)

# A gcluster command is running for the gateway in these states.
_BUSY = ("c", "u", "t")


class IAPGatewayListView(SuperUserRequiredMixin, generic.ListView):
    """Every gateway, one row each"""

    model = IAPGateway
    template_name = "iap_gateway/list.html"

    def get_queryset(self):
        return IAPGateway.objects.order_by("id")

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        # Route counts come from the database; nothing here calls Google
        # Cloud, so the list stays quick however many gateways there are.
        context["gateways"] = [
            (gateway, len(IAPGatewayInfo(gateway).routes())
             if gateway.status != "d" else 0)
            for gateway in context["object_list"]
        ]
        context["loading"] = any(
            gateway.status in _BUSY for gateway in context["object_list"]
        )
        context["navtab"] = "iap-gateway"
        return context


class IAPGatewayDetailView(SuperUserRequiredMixin, generic.DetailView):
    """One gateway: its DNS records, certificate, routes and log.
    ?check=1 also looks the records up in public DNS."""

    model = IAPGateway
    template_name = "iap_gateway/detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        gateway = self.object
        info = IAPGatewayInfo(gateway)
        deployed = gateway.status in ("r", "u")
        dns_checked = deployed and "check" in self.request.GET
        context.update({
            "routes": info.routes() if gateway.status != "d" else [],
            "certificate": info.certificate_state() if deployed else None,
            "records": info.dns_status() if dns_checked else gateway.dns_records(),
            "dns_checked": dns_checked,
            "loading": gateway.status in _BUSY,
            "navtab": "iap-gateway",
        })
        return context


class IAPGatewayStatesView(SuperUserRequiredMixin, generic.View):
    """The certificate's state and each route's health (route_states), which
    the detail page polls: a route works only once its DNS record resolves,
    the certificate is active and its backend passes its health check."""

    def get(self, request, pk):
        gateway = get_object_or_404(IAPGateway, pk=pk)
        if gateway.status not in ("r", "u"):
            return JsonResponse({"certificate": None, "routes": {}})
        info = IAPGatewayInfo(gateway)
        return JsonResponse({
            "certificate": info.certificate_state(),
            "routes": info.route_states(),
        })


class IAPGatewayLogView(SuperUserRequiredMixin, StreamingFileView):
    """The gateway's gcluster.log"""

    def get_file_info(self):
        gateway = get_object_or_404(IAPGateway, pk=self.kwargs["pk"])
        return LocalFile(get_log_file(gateway))


class IAPGatewayCreateView1(SuperUserRequiredMixin, generic.ListView):
    """First step of adding a gateway: choose the credential (and so the
    project) it is deployed with"""

    model = Credential
    template_name = "credential/select_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "iap-gateway"
        return context

    def post(self, request):
        return HttpResponseRedirect(
            reverse(
                "iap-gateway-create2",
                kwargs={"credential": request.POST["credential"]},
            )
        )


class IAPGatewayCreateView2(SuperUserRequiredMixin, CreateView):
    """Second step: the domain and a reserved address in the credential's
    project; saving deploys the gateway"""

    form_class = IAPGatewayForm
    template_name = "iap_gateway/create_form.html"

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
            reverse("backend-iap-gateway-deploy", kwargs={"pk": self.object.pk})
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "iap-gateway"
        return context


class IAPGatewayDeleteView(SuperUserRequiredMixin, DeleteView):
    """Delete the record of a gateway that has nothing in the cloud"""

    model = IAPGateway
    template_name = "iap_gateway/check_delete.html"

    def form_valid(self, form):
        if self.object.status not in ("n", "d"):
            messages.error(
                self.request,
                "Cannot delete - destroy the gateway first.",
            )
            return HttpResponseRedirect(
                reverse("iap-gateway-detail", kwargs={"pk": self.object.pk}))
        messages.success(self.request, f"{self.object} deleted.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("iap-gateways")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["navtab"] = "iap-gateway"
        return context


class IAPGatewayDestroyView(SuperUserRequiredMixin, generic.DetailView):
    """Confirm destroying a gateway"""

    model = IAPGateway
    template_name = "iap_gateway/check_destroy.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["routes"] = IAPGatewayInfo(self.object).routes()
        context["navtab"] = "iap-gateway"
        return context


class BackendDeployIAPGateway(BackendAsyncView):
    """Create the certificate and route any existing apps"""

    @sync_to_async
    def get_orm(self, gateway_id):
        gateway = IAPGateway.objects.get(pk=gateway_id)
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
        IAPGatewayInfo(gateway).deploy()

    async def get(self, request, pk):
        """this will invoke the background tasks and return immediately"""
        # Mixins don't yet work with Async views
        if not await sync_to_async(lambda: request.user.is_authenticated)():
            return redirect_to_login(request.get_full_path)
        await self.test_user_is_cluster_admin(request.user)

        args = await self.get_orm(pk)
        if args:
            await self.create_task("Deploy IAP gateway", *args)
        return HttpResponseRedirect(reverse("iap-gateway-detail", kwargs={"pk": pk}))


class BackendDestroyIAPGateway(BackendAsyncView):
    """Remove the load balancer and certificate, once no app is routed"""

    @sync_to_async
    def get_orm(self, gateway_id):
        gateway = IAPGateway.objects.get(pk=gateway_id)
        if gateway.status in _BUSY + ("d",):
            messages.add_message(
                self.request,
                messages.ERROR,
                f"Cannot destroy - the gateway is {gateway.get_status_display().lower()}.",
            )
            return None
        if IAPGatewayInfo(gateway).routes():
            messages.add_message(
                self.request,
                messages.ERROR,
                "Cannot destroy - apps in this project are still "
                "published through it.",
            )
            return None
        gateway.status = "t"
        gateway.save(update_fields=["status"])
        return (gateway,)

    def cmd(self, unused_task_id, unused_token, gateway):
        IAPGatewayInfo(gateway).destroy()

    async def post(self, request, pk):
        """this will invoke the background tasks and return immediately"""
        # Mixins don't yet work with Async views
        if not await sync_to_async(lambda: request.user.is_authenticated)():
            return redirect_to_login(request.get_full_path)
        await self.test_user_is_cluster_admin(request.user)

        args = await self.get_orm(pk)
        if args:
            await self.create_task("Destroy IAP gateway", *args)
        return HttpResponseRedirect(reverse("iap-gateway-detail", kwargs={"pk": pk}))
