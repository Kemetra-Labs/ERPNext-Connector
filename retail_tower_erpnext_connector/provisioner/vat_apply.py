# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1694 (W10 I-9b) — the ``tenant.vat.apply`` handler (``provisioning-feed.yaml`` 1.3.0-draft, "VAT
switch").

The kind carries the owner's change of the VAT switch to a site that already exists. Backend-Core
offers it only where the deployment sets ``RT_VAT_APPLY_ENABLED``, switched on after this handler is
deployed on the ERP host, so the activation never meets a provisioner that skips it. The sequence, on the site named by
``erpnextSiteRef`` (``siteName``, ``template`` and ``locale`` are compatibility fields here):

1. ``claimed``, keeping the ``leaseId`` (every later call sends it).
2. ``erp_configured``: the SITE CHECK (the site is on this host; its Connector Settings name
   ``connectorRegistrationId``; a site marker, when there is one, names this tenant — an adopted site
   has none), then the fenced ``ensure_vat`` with ``registered = vatRegistered`` and this request's
   ``vatRevisionId``. An older or equal revision changes nothing and the step is still ``done``.
3. ``verified``: the site holds this revision (or a later one) with that record's switch. No
   ``succeeded`` outcome is sent for this kind: Backend-Core records ``succeeded`` on ``verified``.

Nothing is compensated: the site keeps its previous switch until ``ensure_vat`` commits. A ``409
lease_lost`` (the request was superseded by a newer revision) stops the work; the fence keeps a late
write from replacing the newer value.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from .config import ProvisionerConfig
from .errors import (
	AuthRejected,
	ErrorClass,
	FeedUnavailable,
	LeaseLost,
	LeaseTooShort,
	ProtocolError,
	ProvisioningError,
	scrub,
)
from .feed_client import FeedClient, ProvisioningRequest
from .gateway import SiteGateway
from .lease import AckSession
from .outcomes import VERIFIED, report_failure
from .rotate import CredentialRotator
from .vat import site_holds

LOG = logging.getLogger("rt.provisioner")
VAT_APPLY_KIND = "tenant.vat.apply"
_CONFIGURE_STEP = "erp_configured"
_VERIFY_STEP = "verified"
_PASSTHROUGH = (LeaseLost, LeaseTooShort, AuthRejected, FeedUnavailable, ProtocolError)


class VatApplier:
	def __init__(
		self,
		gateway: SiteGateway,
		feed: FeedClient,
		config: ProvisionerConfig,
		*,
		clock: Callable[[], datetime] = lambda: datetime.now(UTC),
		sleep: Callable[[float], None] = time.sleep,
	) -> None:
		self._gw = gateway
		self._feed = feed
		self._c = config
		self._clock = clock
		self._sleep = sleep

	def process(self, request: ProvisioningRequest) -> str:
		session = AckSession(self._feed, request, clock=self._clock, sleep=self._sleep)
		session.ack("claimed", "done")
		if session.lease_id is None:
			raise ProtocolError("claimed: no leaseId on a tenant.vat.apply request")
		try:
			site = self._guard(_CONFIGURE_STEP, lambda: self._site_check(request))
			self._guard(_CONFIGURE_STEP, lambda: self._apply(site, request, session))
			session.ack(_CONFIGURE_STEP, "done")
			self._guard(_VERIFY_STEP, lambda: self._verify(site, request))
			session.ack(_VERIFY_STEP, "done")
		except _StepFailed as failed:
			return report_failure(session, failed.step, failed.error)
		LOG.info("tenant.vat.apply %s: the site holds revision %s", request.id, request.vat_revision_id)
		return VERIFIED

	@staticmethod
	def _guard(step: str, run):
		try:
			return run()
		except _PASSTHROUGH:
			raise
		except ProvisioningError as exc:
			raise _StepFailed(step, exc) from exc
		except Exception as exc:
			raise _StepFailed(
				step,
				ProvisioningError(
					ErrorClass.failed_transient, f"{step} failed", scrub(f"{type(exc).__name__}: {exc}", 1000)
				),
			) from exc

	def _site_check(self, request: ProvisioningRequest) -> str:
		if request.vat_registered is None:
			raise ProvisioningError(
				ErrorClass.permanently_rejected, "tenant.vat.apply carries no vatRegistered"
			)
		site = CredentialRotator._site_ref(request)
		if not self._gw.site_exists(site):
			raise ProvisioningError(
				ErrorClass.conflict, "the site named by erpnextSiteRef is not on this host"
			)
		marker = self._gw.read_marker(site) or {}
		if marker.get("rt_tenant_id") not in (None, request.tenant_id):
			raise ProvisioningError(ErrorClass.conflict, "the site carries another tenant's marker")
		state = self._gw.site_op(site, "inspect")
		if state.get("registration_id") != request.registration_id:
			raise ProvisioningError(ErrorClass.conflict, "Connector Settings name another registration")
		if len(state.get("companies", [])) != 1:
			raise ProvisioningError(ErrorClass.conflict, "the site does not hold exactly one company")
		return site

	def _apply(self, site: str, request: ProvisioningRequest, session: AckSession) -> None:
		if site_holds(self._gw.site_op(site, "inspect").get("vat"), request.vat_revision_id):
			return  # a repeat after a lost acknowledgement: nothing to write
		left = session.remaining_seconds()
		if left < self._c.short_timeout_seconds:
			raise LeaseTooShort("lease too short for the VAT write")  # write nothing, re-pull
		try:
			self._gw.site_op(
				site,
				"ensure_vat",
				{"registered": request.vat_registered, "revision_id": request.vat_revision_id},
				timeout=int(left),
			)
		except TimeoutError as exc:  # killed at the lease end; the site fence covers a late commit
			raise LeaseTooShort("the VAT write ran into the lease end") from exc

	def _verify(self, site: str, request: ProvisioningRequest) -> None:
		if not site_holds(self._gw.site_op(site, "inspect").get("vat"), request.vat_revision_id):
			raise ProvisioningError(
				ErrorClass.failed_transient, "verification incomplete", "the site does not hold the revision"
			)


class _StepFailed(Exception):
	def __init__(self, step: str, error: ProvisioningError) -> None:
		self.step = step
		self.error = error
		super().__init__(str(error))
