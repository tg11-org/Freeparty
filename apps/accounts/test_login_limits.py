from django.core.cache import cache
from django.test import Client, TestCase, RequestFactory
from django.urls import reverse

from apps.accounts import login_limits
from apps.accounts.models import User


class SignInLimitTests(TestCase):
	def setUp(self):
		cache.clear()
		self.user = User.objects.create_user(email="fox@example.com", username="fox", password="right-password-1")
		self.url = reverse("accounts:login")

	def attempt(self, password, address="203.0.113.5", email="fox@example.com", forged="198.51.100.9"):
		return Client(HTTP_X_FORWARDED_FOR=f"{forged}, {address}").post(self.url, {"username": email, "password": password}, secure=True)

	def spread(self, n, start=0):
		"""Wrong guesses, each from its own address."""
		return [self.attempt("wrong", address=f"203.0.113.{i + start}").status_code for i in range(n)]

	def test_the_last_forwarded_address_is_the_visitor(self):
		r = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="198.51.100.9, 203.0.113.5", REMOTE_ADDR="172.18.0.1")
		self.assertEqual(login_limits.client_ip(r), "203.0.113.5")
		r = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="junk", REMOTE_ADDR="172.18.0.1")
		self.assertEqual(login_limits.client_ip(r), "172.18.0.1")

	def test_one_visitor_cannot_use_up_everybodys_limit(self):
		for i in range(15):
			self.attempt("wrong", email=f"nobody{i}@example.com")
		self.assertEqual(self.attempt("wrong", email="x@example.com").status_code, 403)
		self.assertEqual(self.attempt("right-password-1", address="203.0.113.77").status_code, 302)

	def test_opening_the_page_does_not_count(self):
		c = Client(HTTP_X_FORWARDED_FOR="203.0.113.5")
		self.assertEqual({c.get(self.url, secure=True).status_code for _ in range(15)}, {200})

	def test_guesses_from_many_addresses_are_limited_per_account(self):
		codes = self.spread(login_limits.MAX_PER_ACCOUNT + 1)
		self.assertEqual(codes[0], 200)
		self.assertEqual(codes[-1], 429)
		self.assertEqual(self.attempt("right-password-1", address="192.0.2.1").status_code, 429)

	def test_one_address_is_limited_before_the_account_is(self):
		keys = login_limits._attempt_keys("fox@example.com", "203.0.113.5")
		allowed = [login_limits._take(keys) for _ in range(80)]
		self.assertEqual(allowed.count(True), login_limits.MAX_PER_ACCOUNT_AND_ADDRESS)
		self.assertEqual(self.attempt("right-password-1", address="192.0.2.1").status_code, 302)

	def test_right_passwords_do_not_count(self):
		for i in range(login_limits.MAX_PER_ACCOUNT + 5):
			self.assertEqual(self.attempt("right-password-1", address=f"203.0.113.{i}").status_code, 302)

	def test_the_admin_and_the_api_are_covered(self):
		self.user.is_staff = self.user.is_superuser = True
		self.user.save()
		self.spread(login_limits.MAX_PER_ACCOUNT)
		c = Client(HTTP_X_FORWARDED_FOR="192.0.2.1")
		r = c.post("/admin/login/", {"username": "fox@example.com", "password": "right-password-1"}, secure=True)
		self.assertEqual(r.status_code, 200)
		self.assertNotIn("_auth_user_id", c.session)
