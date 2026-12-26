import time
import uuid
from types import SimpleNamespace
from datetime import timedelta
from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import AccountActionToken, RecoveryCode, TOTPDevice, User
from apps.accounts.services import AccountLifecycleService, VerificationService
from apps.accounts.tasks import _deliver_transactional_email, send_password_reset_email
from apps.core.models import AsyncTaskExecution
from apps.profiles.models import GuardianEmailVerificationToken
from tg11_auth.client import Claims
from tg11_auth.models import TG11IdentityLink


class UserModelTests(TestCase):
	def test_user_creation_normalizes_identity(self):
		user = User.objects.create_user(email="TeSt@Example.com", username="MyName", password="secret123")
		self.assertEqual(user.email, "TeSt@example.com".lower())
		self.assertEqual(user.username, "myname")

	def test_username_validation(self):
		user = User(email="valid@example.com", username="Invalid-Name")
		with self.assertRaises(ValidationError):
			user.full_clean()

	def test_email_verification_flow(self):
		user = User.objects.create_user(email="verify@example.com", username="verifyuser", password="secret123")
		token = VerificationService.create_token(user)
		verified_user = VerificationService.verify_token(token)
		self.assertIsNotNone(verified_user)
		assert verified_user is not None
		self.assertTrue(verified_user.email_verified)


class LogoutViewTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.user = User.objects.create_user(
			email="logout@example.com",
			username="logoutuser",
			password="secret123"
		)
		self.logout_url = reverse("accounts:logout")
		self.logged_out_url = reverse("accounts:logged-out")

	def test_logout_redirects_to_logged_out_page(self):
		"""Test that logout redirects to the logged-out confirmation page."""
		self.client.login(username="logoutuser", password="secret123")
		response = self.client.post(self.logout_url)
		self.assertRedirects(response, self.logged_out_url)

	def test_logged_out_page_renders_confirmation_message(self):
		response = self.client.get(self.logged_out_url)
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "You have been successfully logged out")


class LoginViewTests(TestCase):
	def test_login_page_contains_forgot_password_link(self):
		response = self.client.get(reverse("accounts:login"))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, reverse("accounts:password-reset"))


class RecoveryCodeFlowTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.user = User.objects.create_user(
			email="mfa@example.com",
			username="mfauser",
			password="secret123",
		)
		self.user.mark_email_verified()

	@patch("pyotp.TOTP.verify", return_value=True)
	def test_totp_enrollment_generates_recovery_codes(self, _mock_verify):
		self.client.force_login(self.user)
		response = self.client.post(
			reverse("accounts:totp-enroll"),
			{"secret": "JBSWY3DPEHPK3PXP", "code": "123456"},
		)
		self.assertRedirects(response, reverse("accounts:recovery-codes"))
		self.assertTrue(TOTPDevice.objects.filter(user=self.user, verified=True).exists())
		self.assertEqual(RecoveryCode.objects.filter(user=self.user, used_at__isnull=True).count(), 8)
		codes_page = self.client.get(reverse("accounts:recovery-codes"))
		self.assertEqual(codes_page.status_code, 200)
		self.assertContains(codes_page, "unused recovery codes stored for this account")

	def test_totp_confirm_accepts_recovery_code(self):
		TOTPDevice.objects.create(user=self.user, secret="JBSWY3DPEHPK3PXP", verified=True)
		codes = RecoveryCode.replace_codes_for_user(user=self.user)
		session = self.client.session
		session["totp_pending_user_id"] = str(self.user.id)
		session.save()

		response = self.client.post(reverse("accounts:totp-confirm"), {"code": codes[0]})
		self.assertEqual(response.status_code, 302)
		self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.id))
		self.assertEqual(RecoveryCode.objects.filter(user=self.user, used_at__isnull=True).count(), 7)

	def test_regenerate_recovery_codes_replaces_existing_set(self):
		self.client.force_login(self.user)
		TOTPDevice.objects.create(user=self.user, secret="JBSWY3DPEHPK3PXP", verified=True)
		old_codes = RecoveryCode.replace_codes_for_user(user=self.user)

		response = self.client.post(reverse("accounts:recovery-codes-regenerate"))
		self.assertRedirects(response, reverse("accounts:recovery-codes"))
		self.assertEqual(RecoveryCode.objects.filter(user=self.user, used_at__isnull=True).count(), 8)
		self.assertNotEqual(self.client.session.get("totp_recovery_codes"), old_codes)


class PasswordResetAsyncDeliveryTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.user = User.objects.create_user(
			email="reset@example.com",
			username="resetuser",
			password="secret123",
		)

	@override_settings(
		CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
		RATELIMIT_USE_CACHE="default",
	)
	@patch("apps.accounts.forms.send_password_reset_email.delay")
	def test_password_reset_request_enqueues_transactional_task(self, mock_delay):
		response = self.client.post(
			reverse("accounts:password-reset"),
			{"email": self.user.email},
		)

		self.assertRedirects(response, reverse("accounts:password-reset-done"))
		self.assertEqual(mock_delay.call_count, 1)
		kwargs = mock_delay.call_args.kwargs
		self.assertEqual(kwargs["recipient_email"], self.user.email)
		self.assertEqual(kwargs["from_email"], settings.DEFAULT_FROM_EMAIL)
		self.assertIn("password-reset/", kwargs["message"])


class TransactionalEmailTaskTests(TestCase):
	def test_password_reset_email_task_uses_retry_backoff_defaults(self):
		self.assertEqual(send_password_reset_email.autoretry_for, (Exception,))
		self.assertEqual(send_password_reset_email.retry_backoff, True)
		self.assertEqual(send_password_reset_email.retry_backoff_max, 300)
		self.assertEqual(send_password_reset_email.retry_jitter, True)

	@override_settings(DEFAULT_FROM_EMAIL="noreply+tests@freeparty.local")
	@patch("apps.accounts.tasks.send_mail")
	def test_delivery_helper_uses_default_sender_metadata(self, mock_send_mail):
		task = SimpleNamespace(
			name="apps.accounts.tasks.send_system_email",
			max_retries=5,
			request=SimpleNamespace(retries=0, id="task-1"),
		)

		_deliver_transactional_email(
			task=task,
			subject="System email",
			message="Body",
			recipient_list=["user@example.com"],
		)

		mock_send_mail.assert_called_once()
		self.assertEqual(mock_send_mail.call_args.kwargs["from_email"], "noreply+tests@freeparty.local")

	@patch("apps.accounts.tasks.send_mail", side_effect=TimeoutError("smtp timeout"))
	def test_delivery_helper_logs_retry_scheduled_on_transient_failure(self, _mock_send_mail):
		task = SimpleNamespace(
			name="apps.accounts.tasks.send_system_email",
			max_retries=5,
			request=SimpleNamespace(retries=0, id="task-2"),
		)

		with self.assertLogs("apps.core.services.email_observability", level="INFO") as logs:
			with self.assertRaises(TimeoutError):
				_deliver_transactional_email(
					task=task,
					subject="System email",
					message="Body",
					recipient_list=["user@example.com"],
				)

		joined = "\n".join(logs.output)
		self.assertIn("event=failure", joined)
		self.assertIn("event=retry_scheduled", joined)
		self.assertIn("will_retry=True", joined)

	@patch("apps.accounts.tasks.send_mail", side_effect=SMTPRecipientsRefused({"user@example.com": (550, b"unknown user")}))
	def test_delivery_helper_does_not_schedule_retry_on_recipient_refusal(self, _mock_send_mail):
		task = SimpleNamespace(
			name="apps.accounts.tasks.send_system_email",
			max_retries=5,
			request=SimpleNamespace(retries=0, id="task-3"),
		)

		with self.assertLogs("apps.core.services.email_observability", level="INFO") as logs:
			with self.assertRaises(SMTPRecipientsRefused):
				_deliver_transactional_email(
					task=task,
					subject="System email",
					message="Body",
					recipient_list=["user@example.com"],
				)

		joined = "\n".join(logs.output)
		self.assertIn("event=failure", joined)
		self.assertNotIn("event=retry_scheduled", joined)
		self.assertIn("will_retry=False", joined)

	@patch("apps.accounts.tasks.send_mail")
	def test_password_reset_task_records_reliable_execution(self, mock_send_mail):
		send_password_reset_email.run(
			subject="Reset",
			message="Body",
			recipient_email="user@example.com",
			correlation_id="corr-reset-1",
		)
		mock_send_mail.assert_called_once()
		execution = AsyncTaskExecution.objects.filter(task_name=send_password_reset_email.name).first()
		self.assertIsNotNone(execution)
		assert execution is not None
		self.assertEqual(execution.status, AsyncTaskExecution.Status.SUCCEEDED)

	@patch("apps.accounts.tasks.send_mail")
	def test_password_reset_task_is_idempotent_for_same_payload(self, mock_send_mail):
		payload = {
			"subject": "Reset",
			"message": "Body",
			"recipient_email": "user@example.com",
			"correlation_id": "corr-reset-2",
		}
		send_password_reset_email.run(**payload)
		send_password_reset_email.run(**payload)

		self.assertEqual(mock_send_mail.call_count, 1)
		execution = AsyncTaskExecution.objects.get(task_name=send_password_reset_email.name)
		self.assertEqual(execution.status, AsyncTaskExecution.Status.SUCCEEDED)
		self.assertEqual(execution.attempt_count, 1)

	@patch("apps.accounts.tasks.send_mail", side_effect=SMTPRecipientsRefused({"user@example.com": (550, b"unknown user")}))
	def test_password_reset_task_marks_terminal_failure_for_recipient_refusal(self, _mock_send_mail):
		# Should not raise to caller/celery auto-retry path for permanent SMTP recipient rejects.
		send_password_reset_email.run(
			subject="Reset",
			message="Body",
			recipient_email="user@example.com",
			correlation_id="corr-reset-terminal-1",
		)

		execution = AsyncTaskExecution.objects.get(task_name=send_password_reset_email.name)
		self.assertEqual(execution.status, AsyncTaskExecution.Status.FAILED)


class SignupLegalConsentTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.signup_url = reverse("accounts:signup")

	def test_signup_rejects_weak_password_by_validators(self):
		response = self.client.post(
			self.signup_url,
			{
				"email": "weakpass@example.com",
				"username": "weakpass",
				"display_name": "Weak Pass",
				"password1": "12345678",
				"password2": "12345678",
				"accept_tos": "on",
				"accept_guidelines": "on",
			},
		)
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "This password is too common")
		self.assertFalse(User.objects.filter(email="weakpass@example.com").exists())

	def test_signup_requires_terms_and_guidelines_checkboxes(self):
		response = self.client.post(
			self.signup_url,
			{
				"email": "consent1@example.com",
				"username": "consent1",
				"display_name": "Consent User",
				"password1": "secret12345",
				"password2": "secret12345",
			},
		)
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "You must accept the Terms of Service.")
		self.assertContains(response, "You must accept the Community Guidelines.")
		self.assertFalse(User.objects.filter(email="consent1@example.com").exists())

	@override_settings(LEGAL_TOS_VERSION="1.2", LEGAL_GUIDELINES_VERSION="1.3")
	@patch("apps.accounts.views.send_verification_email.delay")
	def test_signup_persists_legal_acceptance_timestamps_and_versions(self, _mock_delay):
		response = self.client.post(
			self.signup_url,
			{
				"email": "consent2@example.com",
				"username": "consent2",
				"display_name": "Consent User 2",
				"password1": "secret12345",
				"password2": "secret12345",
				"accept_tos": "on",
				"accept_guidelines": "on",
			},
		)
		self.assertEqual(response.status_code, 302)
		user = User.objects.get(email="consent2@example.com")
		self.assertIsNotNone(user.tos_accepted_at)
		self.assertIsNotNone(user.guidelines_accepted_at)
		assert user.tos_accepted_at is not None
		assert user.guidelines_accepted_at is not None
		self.assertLessEqual(user.tos_accepted_at, timezone.now())
		self.assertLessEqual(user.guidelines_accepted_at, timezone.now())
		self.assertEqual(user.tos_version_accepted, "1.2")
		self.assertEqual(user.guidelines_version_accepted, "1.3")

	def test_under_18_signup_requires_guardian_email(self):
		response = self.client.post(
			self.signup_url,
			{
				"email": "minor1@example.com",
				"username": "minor1",
				"display_name": "Minor One",
				"password1": "secret12345",
				"password2": "secret12345",
				"accept_tos": "on",
				"accept_guidelines": "on",
				"is_under_18": "on",
			},
		)
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Enter a parent or guardian email for under-18 accounts.")

	@patch("apps.accounts.views.send_verification_email.delay")
	def test_under_18_signup_seeds_minor_profile_and_sends_guardian_email(self, _mock_delay):
		response = self.client.post(
			self.signup_url,
			{
				"email": "minor2@example.com",
				"username": "minor2",
				"display_name": "Minor Two",
				"password1": "secret12345",
				"password2": "secret12345",
				"accept_tos": "on",
				"accept_guidelines": "on",
				"is_under_18": "on",
				"guardian_email": "parent@example.com",
			},
		)
		self.assertEqual(response.status_code, 302)
		user = User.objects.get(email="minor2@example.com")
		profile = user.actor.profile
		self.assertTrue(profile.is_minor_account)
		self.assertTrue(profile.parental_controls_enabled)
		self.assertEqual(profile.guardian_email, "parent@example.com")
		self.assertTrue(GuardianEmailVerificationToken.objects.filter(profile=profile).exists())


@override_settings(EMAIL_VERIFICATION_REQUIRED=True)
class ResendVerificationViewTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.user = User.objects.create_user(email="resend@example.com", username="resenduser", password="secret123")

	def test_get_requires_authentication_and_redirects_to_login(self):
		response = self.client.get(reverse("accounts:resend-verification"))
		self.assertEqual(response.status_code, 302)
		self.assertIn(reverse("accounts:login"), response["Location"])

	def test_get_when_authenticated_redirects_home_with_hint(self):
		self.client.force_login(self.user)
		response = self.client.get(reverse("accounts:resend-verification"))
		self.assertEqual(response.status_code, 302)
		self.assertEqual(response["Location"], reverse("home"))

	@patch("apps.accounts.views.send_verification_email.delay")
	def test_post_enqueues_task_for_unverified_user(self, mock_delay):
		self.client.force_login(self.user)
		response = self.client.post(reverse("accounts:resend-verification"))
		self.assertEqual(response.status_code, 302)
		self.assertEqual(response["Location"], reverse("home"))
		mock_delay.assert_called_once_with(str(self.user.id))

	@patch("apps.accounts.views.send_verification_email.delay")
	def test_post_for_verified_user_does_not_enqueue_task(self, mock_delay):
		self.user.mark_email_verified()
		self.client.force_login(self.user)
		response = self.client.post(reverse("accounts:resend-verification"))
		self.assertEqual(response.status_code, 302)
		self.assertEqual(response["Location"], reverse("home"))
		mock_delay.assert_not_called()


class AccountLifecycleFlowTests(TestCase):
	def setUp(self):
		self.client = Client()
		self.user = User.objects.create_user(email="life@example.com", username="lifeuser", password="secret123")
		self.user.mark_email_verified()

	def test_deactivation_flow_sets_retention_and_sends_recovery_email(self):
		self.client.force_login(self.user)
		response = self.client.post(
			reverse("accounts:manage"),
			{"action": "deactivate", "confirm_deactivate": "on"},
		)
		self.assertEqual(response.status_code, 302)
		self.user.refresh_from_db()
		self.assertFalse(self.user.is_active)
		self.assertIsNotNone(self.user.deactivated_at)
		self.assertIsNotNone(self.user.deactivation_recovery_deadline_at)
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn("reactivation", mail.outbox[0].subject.lower())

	def test_deletion_request_flow_sets_schedule_and_sends_cancel_email(self):
		self.client.force_login(self.user)
		response = self.client.post(
			reverse("accounts:manage"),
			{"action": "delete", "confirm_delete": "on"},
		)
		self.assertEqual(response.status_code, 302)
		self.user.refresh_from_db()
		self.assertFalse(self.user.is_active)
		self.assertIsNotNone(self.user.deletion_requested_at)
		self.assertIsNotNone(self.user.deletion_scheduled_for_at)
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn("deletion", mail.outbox[0].subject.lower())

	def test_reactivate_and_cancel_delete_links_restore_account(self):
		self.user.request_account_deletion(retention_days=30)
		token = AccountLifecycleService.create_action_token(
			user=self.user,
			action=AccountActionToken.ActionType.CANCEL_DELETION,
			ttl_hours=24,
		)
		response = self.client.get(reverse("accounts:cancel-account-deletion", kwargs={"token": token}))
		self.assertEqual(response.status_code, 302)
		self.user.refresh_from_db()
		self.assertTrue(self.user.is_active)
		self.assertIsNone(self.user.deletion_requested_at)

		self.user.deactivate_account(retention_days=365)
		token2 = AccountLifecycleService.create_action_token(
			user=self.user,
			action=AccountActionToken.ActionType.REACTIVATE,
			ttl_hours=24,
		)
		response2 = self.client.get(reverse("accounts:reactivate-account", kwargs={"token": token2}))
		self.assertEqual(response2.status_code, 302)
		self.user.refresh_from_db()
		self.assertTrue(self.user.is_active)
		self.assertIsNone(self.user.deactivated_at)


class AccountRetentionPurgeTests(TestCase):
	def test_purge_expired_accounts_deletes_expired_records(self):
		now = timezone.now()
		expired_delete = User.objects.create_user(email="expired-delete@example.com", username="expdel", password="secret123")
		expired_delete.request_account_deletion(retention_days=30)
		expired_delete.deletion_scheduled_for_at = now - timedelta(days=1)
		expired_delete.save(update_fields=["deletion_scheduled_for_at", "updated_at"])

		expired_deactivate = User.objects.create_user(email="expired-deactivate@example.com", username="expdeact", password="secret123")
		expired_deactivate.deactivate_account(retention_days=365)
		expired_deactivate.deactivation_recovery_deadline_at = now - timedelta(days=1)
		expired_deactivate.save(update_fields=["deactivation_recovery_deadline_at", "updated_at"])

		active_user = User.objects.create_user(email="active-keep@example.com", username="activekeep", password="secret123")

		result = AccountLifecycleService.purge_expired_accounts(dry_run=False)
		self.assertEqual(result["purged_total"], 2)
		self.assertFalse(User.objects.filter(id=expired_delete.id).exists())
		self.assertFalse(User.objects.filter(id=expired_deactivate.id).exists())
		self.assertTrue(User.objects.filter(id=active_user.id).exists())

	def test_purge_dry_run_reports_without_deleting(self):
		u = User.objects.create_user(email="dryrun-delete@example.com", username="dryrundelete", password="secret123")
		u.request_account_deletion(retention_days=30)
		u.deletion_scheduled_for_at = timezone.now() - timedelta(days=2)
		u.save(update_fields=["deletion_scheduled_for_at", "updated_at"])

		result = AccountLifecycleService.purge_expired_accounts(dry_run=True)
		self.assertEqual(result["purged_total"], 1)
		self.assertTrue(User.objects.filter(id=u.id).exists())

class TG11SignInTests(TestCase):
	def _finish_sign_in(self, **claims):
		session = self.client.session
		session["tg11_auth_flow"] = {"state": "s1", "mode": "login", "created": time.time(), "next": ""}
		session.save()
		identity = Claims(subject=str(uuid.uuid4()), account_state="active", email_verified=True, **claims)
		with patch("tg11_auth.views.get_client") as get_client:
			get_client.return_value.exchange.return_value = identity
			return self.client.get(reverse("tg11_auth:callback"), {"state": "s1", "code": "c1"})

	def test_unknown_tg11_identity_is_sent_to_signup_without_an_account(self):
		response = self._finish_sign_in(email="new@example.com", preferred_username="newperson")
		self.assertEqual(response.status_code, 403)
		self.assertContains(response, "Create your FreeParty account first", status_code=403)
		self.assertContains(response, reverse("accounts:signup"), status_code=403)
		self.assertFalse(User.objects.exists())
		self.assertNotIn("_auth_user_id", self.client.session)

	def test_existing_account_signs_in_and_can_unlink(self):
		user = User.objects.create_user(email="known@example.com", username="known", password="secret12345")
		user.mark_email_verified()
		response = self._finish_sign_in(email="known@example.com", preferred_username="known")
		self.assertEqual(response.status_code, 302)
		self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
		response = self.client.post(reverse("tg11_auth:unlink"))
		self.assertEqual(response.status_code, 302)
		self.assertFalse(TG11IdentityLink.objects.filter(user=user).exists())

	def test_unverified_local_account_is_not_linked_by_email(self):
		user = User.objects.create_user(email="known@example.com", username="known", password="secret12345")
		response = self._finish_sign_in(email="known@example.com", preferred_username="known")
		self.assertFalse(TG11IdentityLink.objects.filter(user=user).exists())
		self.assertNotIn("_auth_user_id", self.client.session)
		self.assertNotEqual(response.status_code, 500)
