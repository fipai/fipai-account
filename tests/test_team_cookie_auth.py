from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.jwt import issue_token_pair
from teams.models import TeamMember
from tenants.models import Tenant


class TeamCookieAuthTests(TestCase):
    """浏览器端拿不到 HttpOnly cookie 里的 token 内容,团队接口必须认 cookie 认证。"""

    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(
            username="cookie_owner",
            email="cookie@example.com",
            password="Passw0rd123",
        )
        self.tenant = Tenant.objects.create(
            name="Cookie Tenant",
            slug="cookie-tenant",
            owner=self.user,
            status="active",
            is_active=True,
        )
        TeamMember.objects.create(
            tenant=self.tenant, user=self.user, role="owner", status="active"
        )
        access, _refresh = issue_token_pair(self.user, tenant_id=self.tenant.id)
        self.access = access

    def test_members_list_accepts_cookie_only_request(self):
        self.client.cookies["fip_access_token"] = self.access
        response = self.client.get("/api/teams/members/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]["user_email"], "cookie@example.com")

    def test_invitations_list_accepts_cookie_only_request(self):
        self.client.cookies["fip_access_token"] = self.access
        response = self.client.get("/api/teams/invitations/")
        self.assertEqual(response.status_code, 200)

    def test_invitation_can_be_created_with_cookie_only_request(self):
        self.client.cookies["fip_access_token"] = self.access
        response = self.client.post(
            "/api/teams/invitations/",
            {"tenant_id": self.tenant.id, "email": "invitee@example.com", "role": "member"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["email"], "invitee@example.com")
        self.assertIn("delivery", response.data)

    def test_without_any_credential_still_401(self):
        self.assertEqual(self.client.get("/api/teams/members/").status_code, 401)
        self.assertEqual(self.client.get("/api/teams/invitations/").status_code, 401)
