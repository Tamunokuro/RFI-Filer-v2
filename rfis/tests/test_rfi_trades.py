"""
Tests for multi-trade support on RFIs:
  - creating with a `trades` list
  - the legacy single `trade` staying in sync with trades[0]
  - accepting a legacy single `trade` and backfilling `trades`
  - updating trades re-syncs the primary
"""
from datetime import date, timedelta

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from rfis.models import Member, Project, ProjectMembership, Rfi

from .utils import _make_user_member


class RfiMultiTradeTests(APITestCase):
    def setUp(self):
        self.user, self.member = _make_user_member("mt_pm", Member.Role.PROJECT_MANAGER)
        self.project = Project.objects.create(
            project_number="MT-001", project_name="Multi Trade",
            project_manager=self.member,
        )
        ProjectMembership.objects.create(
            project=self.project, member=self.member, role=self.member.role
        )
        self.client.force_authenticate(self.user)

    def _payload(self, **overrides):
        base = {
            "project": self.project.id,
            "rfi_name": "Multi-trade clash",
            "rfi_number": "MT-001-1",
            "received_date": str(date.today()),
            "due_date": str(date.today() + timedelta(days=7)),
            "priority": "medium",
        }
        base.update(overrides)
        return base

    def test_create_with_multiple_trades(self):
        resp = self.client.post(reverse("rfis:rfi-list"),
                                self._payload(trades=["M", "E"]), format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        rfi = Rfi.objects.get(pk=resp.data["id"])
        self.assertEqual(rfi.trades, ["M", "E"])
        # Primary trade mirrors the first entry
        self.assertEqual(rfi.trade, "M")
        # Response exposes both
        self.assertEqual(resp.data["trades"], ["M", "E"])
        self.assertEqual(resp.data["trade"], "M")

    def test_legacy_single_trade_backfills_trades(self):
        resp = self.client.post(reverse("rfis:rfi-list"),
                                self._payload(trade="S"), format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        rfi = Rfi.objects.get(pk=resp.data["id"])
        self.assertEqual(rfi.trades, ["S"])
        self.assertEqual(rfi.trade, "S")

    def test_create_with_neither_defaults_to_mechanical(self):
        resp = self.client.post(reverse("rfis:rfi-list"),
                                self._payload(), format="json")
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        rfi = Rfi.objects.get(pk=resp.data["id"])
        self.assertEqual(rfi.trades, ["M"])
        self.assertEqual(rfi.trade, "M")

    def test_invalid_trade_code_rejected(self):
        resp = self.client.post(reverse("rfis:rfi-list"),
                                self._payload(trades=["M", "Z"]), format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("trades", resp.data)

    def test_update_trades_resyncs_primary(self):
        create = self.client.post(reverse("rfis:rfi-list"),
                                  self._payload(trades=["M"]), format="json")
        rfi_id = create.data["id"]
        resp = self.client.patch(f"/api/rfis/{rfi_id}/",
                                 {"trades": ["E", "C"]}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        rfi = Rfi.objects.get(pk=rfi_id)
        self.assertEqual(rfi.trades, ["E", "C"])
        self.assertEqual(rfi.trade, "E")

    def test_save_keeps_trade_in_sync_at_model_level(self):
        rfi = Rfi.objects.create(
            project=self.project, author=self.user, trades=["C", "S"],
            rfi_name="Direct", rfi_number="MT-001-9",
            received_date=date.today(), due_date=date.today(),
        )
        # save() synced the primary trade from trades[0]
        self.assertEqual(rfi.trade, "C")
