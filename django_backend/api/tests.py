import tempfile
from datetime import timedelta
from io import BytesIO

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Barangay, Event, EventCategory, Incentive, OTPStore, Participation, Redemption, User

PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64
STRONG_PASSWORD = 'GreenPalawan#2026'


def brgy(name):
    return Barangay.objects.get_or_create(name=name)[0]


def general():
    return EventCategory.objects.get(name='General Cleanup')


def png_upload(name='id.png'):
    return SimpleUploadedFile(name, PNG_BYTES, content_type='image/png')


@override_settings(SUPABASE_URL='', SUPABASE_KEY='', SEMAPHORE_API_KEY='', SEMAPHORE_SENDER_NAME='', OTP_VERIFICATION_ENABLED=True,
                   PRIVATE_UPLOAD_DIR=tempfile.mkdtemp(prefix='eco-ids-'))
class BaseAPITest(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = User.objects.create_user(
            username='kap_santamonica', password=STRONG_PASSWORD, email='admin@example.com',
            phone_number='+639170000001', role='admin', barangay=brgy('Santa Monica'), is_verified=True)
        self.resident = User.objects.create_user(
            username='juan', password=STRONG_PASSWORD, email='juan@example.com',
            phone_number='+639170000002', role='resident', barangay=brgy('Santa Monica'),
            is_verified=True, points=100)
        self.other_resident = User.objects.create_user(
            username='maria', password=STRONG_PASSWORD, email='maria@example.com',
            phone_number='+639170000003', role='resident', barangay=brgy('Santa Monica'),
            is_verified=True, points=100)

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client


class DevBypassRemovedTests(BaseAPITest):

    def test_ai_endpoints_reject_bypass_header(self):
        for method, url in [('post', '/api/ai/chat/'), ('get', '/api/ai/tips/'),
                            ('get', '/api/ai/scheduling/'), ('get', '/api/ai/reminders/')]:
            response = getattr(self.client, method)(url, HTTP_X_DEV_BYPASS='DEV_BYPASS_TOKEN')
            self.assertEqual(response.status_code, 401, url)


class RoleEnforcementTests(BaseAPITest):

    def test_resident_blocked_from_admin_endpoints(self):
        client = self.as_user(self.resident)
        checks = [
            ('get', '/api/auth/users'),
            ('get', '/api/auth/users/export'),
            ('post', f'/api/auth/users/verify/{self.other_resident.id}'),
            ('post', f'/api/auth/users/{self.other_resident.id}/award-points'),
            ('get', '/api/events/global-logs'),
            ('post', '/api/events/'),
            ('post', '/api/incentives/'),
            ('get', '/api/auth/transfer/incoming'),
        ]
        for method, url in checks:
            response = getattr(client, method)(url, {}, format='json')
            self.assertEqual(response.status_code, 403, url)

    def test_resident_cannot_toggle_verification(self):
        self.as_user(self.resident).post(f'/api/auth/users/verify/{self.other_resident.id}')
        self.other_resident.refresh_from_db()
        self.assertTrue(self.other_resident.is_verified)

    def test_admin_portal_rejects_resident_at_login(self):
        response = self.client.post('/api/auth/login', {
            'username': 'juan', 'password': STRONG_PASSWORD, 'portal': 'admin'}, format='json')
        self.assertEqual(response.status_code, 403)


class LoginSecurityTests(BaseAPITest):

    def test_lockout_after_five_failures(self):
        for _ in range(5):
            self.client.post('/api/auth/login', {'username': 'juan', 'password': 'wrong'}, format='json')
        response = self.client.post('/api/auth/login', {
            'username': 'juan', 'password': STRONG_PASSWORD}, format='json')
        self.assertEqual(response.status_code, 429)

    def test_login_returns_refresh_token_that_works(self):
        response = self.client.post('/api/auth/login', {
            'username': 'juan', 'password': STRONG_PASSWORD, 'portal': 'resident'}, format='json')
        self.assertEqual(response.status_code, 200)
        refresh = self.client.post('/api/auth/token/refresh', {'refresh': response.data['refresh_token']},
                                   format='json')
        self.assertEqual(refresh.status_code, 200)
        self.assertIn('access', refresh.data)


def signup_code(email, code='246810'):
    OTPStore.objects.create(email=email, otp_code=code, purpose='signup')
    return code


class RegistrationValidationTests(BaseAPITest):

    def payload(self, **overrides):
        data = {'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '09171234567',
                'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Santa Monica', 'id_image': png_upload(),
                'otp_code': signup_code('pedro@example.com')}
        data.update(overrides)
        return data

    def test_valid_signup_normalizes_phone(self):
        response = self.client.post('/api/auth/register', self.payload(), format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(User.objects.get(username='pedro').phone_number, '+639171234567')

    def test_rejects_letters_in_phone(self):
        response = self.client.post('/api/auth/register', self.payload(phone_number='abc123'), format='multipart')
        self.assertEqual(response.status_code, 400)

    def test_rejects_weak_password(self):
        response = self.client.post('/api/auth/register', self.payload(password='12345678'), format='multipart')
        self.assertEqual(response.status_code, 400)

    def test_rejects_non_image_upload(self):
        fake = SimpleUploadedFile('id.png', b'<script>alert(1)</script>', content_type='image/png')
        response = self.client.post('/api/auth/register', self.payload(id_image=fake), format='multipart')
        self.assertEqual(response.status_code, 400)

    def test_rejects_missing_id_for_residents(self):
        data = self.payload()
        data.pop('id_image')
        response = self.client.post('/api/auth/register', data, format='multipart')
        self.assertEqual(response.status_code, 400)

    def test_non_resident_role_is_refused(self):
        response = self.client.post('/api/auth/register', self.payload(role='superuser'), format='multipart')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username='pedro').exists())


class OTPTests(BaseAPITest):

    def test_expired_otp_rejected(self):
        otp = OTPStore.objects.create(email=self.resident.email, phone_number=self.resident.phone_number,
                                      otp_code='123456')
        OTPStore.objects.filter(pk=otp.pk).update(created_at=timezone.now() - timedelta(minutes=11))
        response = self.client.post('/api/auth/reset-password', {
            'identifier': self.resident.email, 'otp_code': '123456', 'new_password': 'NewGreen#2026'},
            format='json')
        self.assertEqual(response.status_code, 400)

    def test_fresh_otp_works_with_phone_identifier(self):
        OTPStore.objects.create(email=self.resident.email, phone_number=self.resident.phone_number,
                                otp_code='654321')
        response = self.client.post('/api/auth/reset-password', {
            'identifier': '09170000002', 'otp_code': '654321', 'new_password': 'NewGreen#2026'},
            format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.resident.refresh_from_db()
        self.assertTrue(self.resident.check_password('NewGreen#2026'))


@override_settings(SEMAPHORE_API_KEY='test-key')
class SignupCodeTests(BaseAPITest):

    details = {'username': 'pedro', 'email': 'Pedro@Example.com', 'phone_number': '09171234567'}

    def register(self, code):
        return self.client.post('/api/auth/register', {
            **self.details, 'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Santa Monica',
            'id_image': png_upload(), 'otp_code': code}, format='multipart')

    def test_code_is_texted_and_creates_account(self):
        from unittest import mock
        from django.core import mail
        with mock.patch('api.views_auth.requests.post', return_value=semaphore_reply()) as post:
            response = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(mail.outbox), 0)
        code = OTPStore.objects.get(email='pedro@example.com', purpose='signup', is_used=False).otp_code
        self.assertEqual(post.call_args.kwargs['data']['code'], code)

        verify = self.client.post('/api/auth/register/verify-code', {'email': 'pedro@example.com', 'otp_code': code}, format='json')
        self.assertEqual(verify.status_code, 200)
        self.assertEqual(self.register(code).status_code, 201)
        self.assertTrue(OTPStore.objects.get(otp_code=code).is_used)

    def test_register_without_valid_code_fails(self):
        self.assertEqual(self.register('').status_code, 400)
        self.assertEqual(self.register('000000').status_code, 400)
        self.assertFalse(User.objects.filter(username='pedro').exists())

    def test_password_reset_code_cannot_create_account(self):
        OTPStore.objects.create(email='pedro@example.com', otp_code='135791', purpose='reset')
        self.assertEqual(self.register('135791').status_code, 400)

    def test_expired_code_rejected(self):
        code = signup_code('pedro@example.com')
        OTPStore.objects.filter(otp_code=code).update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self.register(code).status_code, 400)

    def test_send_code_rejects_taken_email(self):
        response = self.client.post('/api/auth/register/send-code', {**self.details, 'email': self.resident.email}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(OTPStore.objects.filter(purpose='signup').exists())


def semaphore_reply(ok=True):
    from unittest import mock
    reply = mock.Mock(ok=ok, status_code=200 if ok else 401)
    reply.json.return_value = [{'message_id': 1234, 'status': 'Pending'}] if ok else {'apikey': ['Invalid API key']}
    return reply


@override_settings(SEMAPHORE_API_KEY='test-key', SEMAPHORE_SENDER_NAME='EcoConnect')
class SmsCodeTests(BaseAPITest):

    details = {'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '+63 917 123 4567'}

    def test_signup_code_is_texted_to_phone(self):
        from unittest import mock
        from django.core import mail
        with mock.patch('api.views_auth.requests.post', return_value=semaphore_reply()) as post:
            response = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['channel'], response.data['sent_to']), ('sms', '0917****567'))
        self.assertEqual(len(mail.outbox), 0)
        sent = post.call_args.kwargs['data']
        code = OTPStore.objects.get(email='pedro@example.com', purpose='signup', is_used=False).otp_code
        self.assertEqual((sent['number'], sent['code'], sent['sendername'], sent['apikey']),
                         ('09171234567', code, 'EcoConnect', 'test-key'))
        self.assertIn('{otp}', sent['message'])

    def test_reset_code_is_texted_and_works(self):
        from unittest import mock
        with mock.patch('api.views_auth.requests.post', return_value=semaphore_reply()) as post:
            response = self.client.post('/api/auth/forgot-password', {'identifier': '09170000002'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['channel'], 'sms')
        code = post.call_args.kwargs['data']['code']
        verify = self.client.post('/api/auth/verify-otp', {'identifier': '09170000002', 'otp_code': code}, format='json')
        self.assertEqual(verify.status_code, 200)

    def test_failed_sms_is_reported_and_never_emailed(self):
        from unittest import mock
        from django.core import mail
        with mock.patch('api.views_auth.requests.post', return_value=semaphore_reply(ok=False)):
            response = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(mail.outbox), 0)

    def test_unapproved_sender_name_retries_with_default_sender(self):
        from unittest import mock
        rejected = mock.Mock(ok=False, status_code=400)
        rejected.json.return_value = {'sendername': ['The selected sendername is invalid.']}
        with mock.patch('api.views_auth.requests.post', side_effect=[rejected, semaphore_reply()]) as post:
            response = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(post.call_count, 2)
        self.assertNotIn('sendername', post.call_args.kwargs['data'])

    def test_resend_waits_a_minute(self):
        from unittest import mock
        with mock.patch('api.views_auth.requests.post', return_value=semaphore_reply()) as post:
            first = self.client.post('/api/auth/register/send-code', self.details, format='json')
            second = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual((first.status_code, second.status_code), (200, 429))
        self.assertEqual(post.call_count, 1)


@override_settings(OTP_VERIFICATION_ENABLED=False)
class OtpSwitchedOffTests(BaseAPITest):

    details = {'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '09171234567'}

    def test_signup_skips_the_code(self):
        from unittest import mock
        with mock.patch('api.views_auth.requests.post') as post:
            check = self.client.post('/api/auth/register/send-code', self.details, format='json')
        self.assertEqual(check.status_code, 200)
        self.assertFalse(check.data['verification_required'])
        post.assert_not_called()
        response = self.client.post('/api/auth/register', {
            **self.details, 'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Santa Monica', 'id_image': png_upload()}, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)

    def test_signup_still_checks_duplicates(self):
        check = self.client.post('/api/auth/register/send-code', {**self.details, 'email': self.resident.email}, format='json')
        self.assertEqual(check.status_code, 400)

    def test_forgot_password_is_paused(self):
        response = self.client.post('/api/auth/forgot-password', {'identifier': '09170000002'}, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertFalse(OTPStore.objects.exists())


class NamesAndPrivacyTests(BaseAPITest):

    def outsider(self):
        return User.objects.create_user(username='lito', password=STRONG_PASSWORD, email='lito@example.com',
                                        phone_number='+639170000009', role='resident', barangay=brgy('Tiniguiban'))

    def test_signup_requires_and_saves_names(self):
        base = {'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '09171234567',
                'password': STRONG_PASSWORD, 'barangay': 'Santa Monica', 'id_image': png_upload(),
                'otp_code': signup_code('pedro@example.com')}
        missing = self.client.post('/api/auth/register', {**base, 'last_name': 'Santos'}, format='multipart')
        self.assertEqual(missing.status_code, 400)
        self.assertIn('First name', missing.data['message'])
        bad = self.client.post('/api/auth/register', {**base, 'id_image': png_upload(), 'first_name': 'P3dro', 'last_name': 'Santos'}, format='multipart')
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post('/api/auth/register', {**base, 'id_image': png_upload(), 'first_name': '  María  Luz ',
                                                     'last_name': "Dela Cruz-O'Neil"}, format='multipart')
        self.assertEqual(ok.status_code, 201, ok.data)
        pedro = User.objects.get(username='pedro')
        self.assertEqual(pedro.full_name, "María Luz Dela Cruz-O'Neil")

    def test_names_in_api_and_short_on_leaderboard(self):
        self.resident.first_name, self.resident.last_name = 'Juan', 'Dela Cruz'
        self.resident.save()
        me = self.as_user(self.resident).get('/api/auth/me')
        self.assertEqual(me.data['full_name'], 'Juan Dela Cruz')
        board = self.as_user(self.resident).get('/api/events/leaderboard')
        self.assertIn('Juan D.', [row['full_name'] for row in board.data])

    def test_profile_can_set_names(self):
        response = self.as_user(self.resident).post('/api/auth/profile/update', {'first_name': 'Juan', 'last_name': 'Reyes'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['user']['full_name'], 'Juan Reyes')
        empty = self.as_user(self.resident).post('/api/auth/profile/update', {'first_name': ' '})
        self.assertEqual(empty.status_code, 400)

    def test_officials_cannot_see_other_barangays(self):
        lito = self.outsider()
        self.assertEqual(self.as_user(self.admin).get('/api/auth/users/search?query=lito').status_code, 404)
        listed = self.as_user(self.admin).get('/api/auth/users')
        self.assertNotIn(lito.id, [u['id'] for u in listed.data])

    def test_officials_cannot_pull_in_residents_from_other_barangays(self):
        lito = self.outsider()
        response = self.as_user(self.admin).post(f'/api/auth/users/transfer/{lito.id}', {'new_barangay': 'Santa Monica'}, format='json')
        self.assertEqual(response.status_code, 403)
        lito.refresh_from_db()
        self.assertEqual(lito.barangay.name, 'Tiniguiban')
        moved = self.as_user(self.admin).post(f'/api/auth/users/transfer/{self.resident.id}', {'new_barangay': 'Tiniguiban'}, format='json')
        self.assertEqual(moved.status_code, 200)


class RedemptionTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=50, stock=1)

    def test_last_item_can_only_be_redeemed_once(self):
        first = self.as_user(self.resident).post('/api/finance/redemption/request',
                                                 {'incentive_id': self.item.id}, format='json')
        second = self.as_user(self.other_resident).post('/api/finance/redemption/request',
                                                        {'incentive_id': self.item.id}, format='json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 400)
        self.item.refresh_from_db()
        self.assertEqual(self.item.stock, 0)

    def test_client_cannot_choose_price(self):
        response = self.as_user(self.resident).post('/api/finance/redemption/request',
                                                    {'incentive_id': self.item.id, 'points_spent': -500}, format='json')
        self.as_user(self.admin).post(f"/api/finance/redemption/approve/{response.data['id']}")
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 50)

    def test_reject_refunds_points_and_stock(self):
        self.as_user(self.resident).post('/api/finance/redemption/request',
                                         {'incentive_id': self.item.id}, format='json')
        redemption = Redemption.objects.get(user=self.resident)
        response = self.as_user(self.admin).post(f'/api/finance/redemption/reject/{redemption.id}')
        self.assertEqual(response.status_code, 200)
        self.resident.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual((self.resident.points, self.item.stock), (100, 1))


class RewardClaimQrTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=30, stock=5, max_per_claim=2)
        response = self.as_user(self.resident).post('/api/finance/redemption/request',
                                                    {'incentive_id': self.item.id, 'quantity': 2}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.claim = Redemption.objects.get(pk=response.data['id'])

    def qr(self, user=None):
        return self.as_user(user or self.resident).get(f'/api/finance/redemption/{self.claim.id}/qr')

    def scan(self, official=None, **payload):
        return self.as_user(official or self.admin).post('/api/finance/redemption/scan', payload, format='json')

    def test_claim_reserves_points_and_stock_and_gets_a_code(self):
        self.resident.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual((self.resident.points, self.item.stock, self.claim.status), (100, 3, 'Pending'))
        self.assertEqual(len(self.claim.claim_code), 8)
        me = self.as_user(self.resident).get('/api/auth/me').data
        self.assertEqual((me['reserved_points'], me['available_points']), (60, 40))
        self.scan(token=self.qr().data['token'])
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 40)

    def test_only_owner_can_open_the_qr(self):
        self.assertEqual(self.qr().status_code, 200)
        self.assertEqual(self.qr(self.other_resident).status_code, 404)

    def test_scanning_qr_releases_once(self):
        token = self.qr().data['token']
        first = self.scan(token=token)
        self.assertEqual((first.status_code, first.data['result']), (200, 'released'))
        self.assertIn('2 × Rice 1kg', first.data['message'])
        self.claim.refresh_from_db()
        self.assertEqual((self.claim.status, self.claim.claimed_by_id), ('Claimed', self.admin.id))
        again = self.scan(token=token)
        self.assertEqual(again.data['result'], 'already')

    def test_typed_code_works(self):
        code = self.qr().data['code']
        self.assertEqual(self.scan(code=code.lower()).data['result'], 'released')

    def test_bad_codes_and_event_tickets_are_rejected(self):
        self.assertEqual(self.scan(token='ECOR:forged').data['result'], 'invalid')
        self.assertEqual(self.scan(code='AAAA-AAAA').data['result'], 'invalid')
        self.assertEqual(self.scan(token='ECO2:something').status_code, 400)
        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, 'Pending')

    def test_other_barangay_official_cannot_release(self):
        outsider = User.objects.create_user(username='kap_other', password=STRONG_PASSWORD, email='o@example.com',
                                            phone_number='+639170000099', role='admin', barangay=brgy('Tiniguiban'), is_verified=True)
        response = self.scan(official=outsider, token=self.qr().data['token'])
        self.assertEqual(response.status_code, 403)
        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, 'Pending')

    def test_rejected_claim_cannot_be_scanned(self):
        token = self.qr().data['token']
        self.as_user(self.admin).post(f'/api/finance/redemption/reject/{self.claim.id}')
        self.assertEqual(self.scan(token=token).data['result'], 'rejected')


class ConnectedSchemaTests(BaseAPITest):

    def test_tables_use_plain_names(self):
        from django.db import connection
        tables = set(connection.introspection.table_names())
        expected = {'barangays', 'users', 'event_categories', 'events', 'event_participants', 'rewards',
                    'reward_claims', 'point_awards', 'transfer_requests', 'otp_codes'}
        self.assertTrue(expected <= tables, expected - tables)
        self.assertFalse([t for t in tables if t.startswith('api_')])

    def test_reference_data_is_seeded(self):
        self.assertEqual(set(Barangay.objects.values_list('name', flat=True)) >= {'Santa Monica', 'Tiniguiban', 'Tagburos'}, True)
        self.assertEqual(EventCategory.objects.count(), 7)

    def test_unknown_barangay_is_rejected_at_signup(self):
        response = self.client.post('/api/auth/register', {
            'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '09171234567',
            'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Atlantis',
            'id_image': png_upload(), 'otp_code': signup_code('pedro@example.com')}, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertIn('not a registered barangay', response.data['message'])

    def test_reward_claim_links_to_reward_and_refund_uses_it(self):
        item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=30, stock=2)
        response = self.as_user(self.resident).post('/api/finance/redemption/request', {'incentive_id': item.id}, format='json')
        claim = Redemption.objects.get(pk=response.data['id'])
        self.assertEqual(claim.reward_id, item.id)
        item.refresh_from_db()
        self.assertEqual(item.stock, 1)
        item.name = 'Rice 1 kilo'
        item.save(update_fields=['name'])
        self.as_user(self.admin).post(f'/api/finance/redemption/reject/{claim.id}')
        item.refresh_from_db()
        self.assertEqual(item.stock, 2)

    def test_transfer_decision_records_official(self):
        from .models import TransferRequest
        brgy('Tiniguiban')
        self.as_user(self.resident).post('/api/auth/transfer/request', {'target_barangay': 'Tiniguiban'}, format='json')
        transfer = TransferRequest.objects.get(user=self.resident)
        self.assertEqual((transfer.source_barangay.name, transfer.target_barangay.name), ('Santa Monica', 'Tiniguiban'))
        kap = User.objects.create_user(username='kap_tini', password=STRONG_PASSWORD, email='kt@example.com',
                                       phone_number='+639170000077', role='admin', barangay=brgy('Tiniguiban'), is_verified=True)
        response = self.as_user(kap).post('/api/auth/transfer/decision', {'request_id': transfer.id, 'decision': 'Approved'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        transfer.refresh_from_db()
        self.resident.refresh_from_db()
        self.assertEqual((transfer.decided_by_id, self.resident.barangay.name), (kap.id, 'Tiniguiban'))
        self.assertIsNotNone(transfer.decided_at)

    def test_one_ticket_per_resident_per_event(self):
        from django.db import IntegrityError, transaction
        event = Event.objects.create(category=general(), title='Drive', description='x', location='Bay',
                                     date='2099-01-01', time='08:00', organizer=self.admin, barangay=brgy('Santa Monica'))
        Participation.objects.create(user=self.resident, event=event)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Participation.objects.create(user=self.resident, event=event)

    def test_barangay_in_use_cannot_be_deleted(self):
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            brgy('Santa Monica').delete()


class TransferResetsPointsTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        from .models import TransferRequest
        self.TransferRequest = TransferRequest
        self.tini = brgy('Tiniguiban')
        self.kap_tini = User.objects.create_user(username='kap_tini', password=STRONG_PASSWORD, email='kt@example.com',
                                                 phone_number='+639170000077', role='admin', barangay=self.tini, is_verified=True)
        self.item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=30, stock=5, max_per_claim=2)
        self.claim = Redemption.objects.create(user=self.resident, reward=self.item, item_name='Rice 1kg', quantity=2, points_spent=60)
        Incentive.objects.filter(pk=self.item.pk).update(stock=3)
        self.upcoming = Event.objects.create(category=general(), title='Next drive', description='x', location='Bay',
                                             date='2099-01-01', time='07:00', organizer=self.admin, barangay=brgy('Santa Monica'))
        self.past = Event.objects.create(category=general(), title='Old drive', description='x', location='Bay',
                                         date='2026-01-01', time='07:00', organizer=self.admin, barangay=brgy('Santa Monica'),
                                         status='completed', points_reward=20)
        Participation.objects.create(user=self.resident, event=self.upcoming)
        Participation.objects.create(user=self.resident, event=self.past, status='attended')
        User.objects.filter(pk=self.resident.pk).update(peak_points=150)

    def check_moved(self):
        self.resident.refresh_from_db()
        self.item.refresh_from_db()
        self.claim.refresh_from_db()
        self.assertEqual((self.resident.barangay.name, self.resident.points), ('Tiniguiban', 0))
        self.assertEqual(self.resident.peak_points, 150)
        self.assertEqual(self.as_user(self.resident).get('/api/auth/me').data['title'], 'Super Tropikal')
        self.assertEqual((self.claim.status, self.item.stock), ('Rejected', 5))
        self.assertFalse(Participation.objects.filter(user=self.resident, event=self.upcoming).exists())
        self.assertTrue(Participation.objects.filter(user=self.resident, event=self.past, status='attended').exists())

    def test_approved_request_resets_points(self):
        self.as_user(self.resident).post('/api/auth/transfer/request', {'target_barangay': 'Tiniguiban'}, format='json')
        transfer = self.TransferRequest.objects.get(user=self.resident)
        response = self.as_user(self.kap_tini).post('/api/auth/transfer/decision',
                                                    {'request_id': transfer.id, 'decision': 'Approved'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['points_forfeited'], 100)
        self.check_moved()

    def test_rejected_request_keeps_points(self):
        self.as_user(self.resident).post('/api/auth/transfer/request', {'target_barangay': 'Tiniguiban'}, format='json')
        transfer = self.TransferRequest.objects.get(user=self.resident)
        self.as_user(self.kap_tini).post('/api/auth/transfer/decision', {'request_id': transfer.id, 'decision': 'Rejected'}, format='json')
        self.resident.refresh_from_db()
        self.claim.refresh_from_db()
        self.assertEqual((self.resident.points, self.resident.barangay.name, self.claim.status), (100, 'Santa Monica', 'Pending'))

    def test_direct_move_resets_points_and_is_recorded(self):
        response = self.as_user(self.admin).post(f'/api/auth/users/transfer/{self.resident.id}', {'new_barangay': 'Tiniguiban'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['points_forfeited'], 100)
        self.check_moved()
        record = self.TransferRequest.objects.get(user=self.resident)
        self.assertEqual((record.status, record.decided_by_id, record.points_forfeited), ('Approved', self.admin.id, 100))


class AttendanceTests(BaseAPITest):

    def test_double_verification_awards_once(self):
        event = Event.objects.create(category=general(), title='Coastal Cleanup', description='Bring gloves', location='Beach',
                                     date='2099-01-01', time='08:00', organizer=self.admin,
                                     points_reward=20, barangay=brgy('Santa Monica'))
        participation = Participation.objects.create(user=self.resident, event=event)
        client = self.as_user(self.admin)
        client.post(f'/api/events/verify/{participation.id}')
        client.post(f'/api/events/verify/{participation.id}')
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 120)


class EventValidationTests(BaseAPITest):

    def event(self, **overrides):
        data = {'title': 'Tree Planting', 'description': 'Plant mangroves', 'location': 'Bay',
                'date': (timezone.now().date() + timedelta(days=3)).isoformat(), 'time': '07:00',
                'points_reward': 20, 'category': 'Tree Planting'}
        data.update(overrides)
        return self.as_user(self.admin).post('/api/events/', data, format='json')

    def test_valid_event_is_forced_into_admins_barangay(self):
        response = self.event(barangay='Some Other Barangay')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['barangay'], 'Santa Monica')

    def test_rejects_zero_points_past_date_and_long_text(self):
        self.assertEqual(self.event(points_reward=0).status_code, 400)
        self.assertEqual(self.event(date='2000-01-01').status_code, 400)
        self.assertEqual(self.event(description='x' * 10_000).status_code, 400)


class PrivacyTests(BaseAPITest):

    def test_leaderboard_hides_pii(self):
        response = self.client.get('/api/events/leaderboard?barangay=Santa Monica')
        self.assertEqual(response.status_code, 200)
        for row in response.data:
            self.assertNotIn('phone_number', row)
            self.assertNotIn('email', row)
            self.assertNotIn('id_image', row)


class PaginationTests(BaseAPITest):

    def test_users_endpoint_paginates(self):
        response = self.as_user(self.admin).get('/api/auth/users?page=1&page_size=2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 3)
        self.assertEqual(len(response.data['results']), 2)

    def test_plain_list_reports_total_header(self):
        response = self.as_user(self.admin).get('/api/auth/users')
        self.assertEqual(response['X-Total-Count'], '3')


class GeminiChatTests(BaseAPITest):

    def chat(self, payload):
        return self.as_user(self.resident).post('/api/ai/chat/', payload, format='json')

    def test_fallback_without_api_key(self):
        from unittest import mock
        with mock.patch.dict('os.environ', {'GEMINI_API_KEY': ''}):
            response = self.chat({'message': 'How many points do I have?'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['source'], 'fallback')
        self.assertIn('100', response.data['response'])

    def gemini(self, reply, message='What can I do this week?', **extra):
        import json
        from unittest import mock
        fake_client = mock.Mock()
        text = reply if isinstance(reply, str) else json.dumps(reply)
        fake_client.models.generate_content.return_value = mock.Mock(text=text)
        with mock.patch('api.views_ai.get_gemini_client', return_value=fake_client):
            response = self.chat({'message': message, **extra})
        return response, fake_client.models.generate_content.call_args.kwargs

    def test_uses_gemini_with_context_and_history(self):
        response, kwargs = self.gemini({'scope': 'ecoconnect', 'answerable': True, 'answer': 'Join the coastal cleanup!'},
                                       history=[{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'Hello!'}])
        self.assertEqual(response.data, {'response': 'Join the coastal cleanup!', 'scope': 'ecoconnect',
                                         'answerable': True, 'source': 'gemini'})
        self.assertEqual(len(kwargs['contents']), 3)
        instruction = kwargs['config'].system_instruction
        self.assertIn('Santa Monica', instruction)
        self.assertIn('Eco-Points: 100', instruction)
        self.assertEqual(kwargs['config'].response_mime_type, 'application/json')

    def test_knowledge_base_is_included(self):
        _, kwargs = self.gemini({'scope': 'greeting', 'answerable': True, 'answer': 'Hi!'})
        instruction = kwargs['config'].system_instruction
        for fact in ('ECOCONNECT GUIDE', 'Republic Act 9003', 'HOLDS the points', 'Halaman Master (500 pts)',
                     'WHAT YOU CANNOT DO', 'out_of_scope'):
            self.assertIn(fact, instruction)

    def test_live_data_has_events_rewards_and_holds(self):
        item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=30, stock=4)
        Redemption.objects.create(user=self.resident, reward=item, item_name='Rice 1kg', points_spent=30)
        Event.objects.create(category=general(), title='Bay cleanup', description='x', location='Baywalk',
                             date=(timezone.now().date() + timedelta(days=3)).isoformat(), time='07:00',
                             organizer=self.admin, barangay=brgy('Santa Monica'), points_reward=25, max_participants=10)
        _, kwargs = self.gemini({'scope': 'ecoconnect', 'answerable': True, 'answer': 'ok'})
        instruction = kwargs['config'].system_instruction
        self.assertIn('Bay cleanup', instruction)
        self.assertIn('10 of 10 slots left', instruction)
        self.assertIn('Rice 1kg: 30 points each, 4 left', instruction)
        self.assertIn('held for reserved rewards: 30; available to reserve: 70', instruction)

    def test_no_private_data_of_other_users(self):
        _, kwargs = self.gemini({'scope': 'ecoconnect', 'answerable': True, 'answer': 'ok'})
        instruction = kwargs['config'].system_instruction
        self.assertNotIn(self.other_resident.email, instruction)
        self.assertNotIn(self.other_resident.phone_number, instruction)

    def test_out_of_scope_is_replaced_by_fixed_refusal(self):
        response, _ = self.gemini({'scope': 'out_of_scope', 'answerable': True, 'answer': 'The capital of France is Paris.'},
                                  message='What is the capital of France?')
        self.assertEqual(response.data['scope'], 'out_of_scope')
        self.assertNotIn('Paris', response.data['response'])
        self.assertIn('I can only help with EcoConnect', response.data['response'])

    def test_unknown_scope_is_treated_as_out_of_scope(self):
        response, _ = self.gemini({'scope': 'politics', 'answerable': True, 'answer': 'Vote for X'})
        self.assertEqual(response.data['scope'], 'out_of_scope')
        self.assertNotIn('Vote', response.data['response'])

    def test_missing_data_states_the_limit(self):
        response, _ = self.gemini({'scope': 'ecoconnect', 'answerable': False,
                                   'answer': 'Please ask your barangay official about next month.'},
                                  message='Will there be a cleanup next month?')
        self.assertTrue(response.data['response'].startswith("I don't have that information in EcoConnect."))
        self.assertFalse(response.data['answerable'])

    def test_fallback_declines_unrelated_questions(self):
        from unittest import mock
        with mock.patch.dict('os.environ', {'GEMINI_API_KEY': ''}):
            response = self.chat({'message': 'Solve 2x + 3 = 7'})
        self.assertEqual((response.data['source'], response.data['scope']), ('fallback', 'out_of_scope'))
        self.assertIn("can't help with other topics", response.data['response'])

    def test_gemini_error_falls_back(self):
        from unittest import mock
        fake_client = mock.Mock()
        fake_client.models.generate_content.side_effect = RuntimeError('quota exceeded')
        with mock.patch('api.views_ai.get_gemini_client', return_value=fake_client):
            response = self.chat({'message': 'recycling tips?'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['source'], 'fallback')

    def test_timeout_meets_google_minimum(self):
        from . import views_ai
        self.assertGreaterEqual(views_ai.GEMINI_TIMEOUT_MS, 10_000)


class PointsHeldUntilReleaseTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=30, stock=10, max_per_claim=3)

    def reserve(self, quantity=1, user=None):
        return self.as_user(user or self.resident).post('/api/finance/redemption/request',
                                                        {'incentive_id': self.item.id, 'quantity': quantity}, format='json')

    def test_points_are_held_not_deducted_until_release(self):
        claim = self.reserve(2).data
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 100)
        self.as_user(self.admin).post(f"/api/finance/redemption/approve/{claim['id']}")
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 40)

    def test_reservations_cannot_exceed_available_points(self):
        self.assertEqual(self.reserve(3).status_code, 201)
        second = self.reserve(1)
        self.assertEqual(second.status_code, 400)
        self.assertIn('already reserved', second.data['message'])

    def test_rejecting_releases_the_hold_without_touching_points(self):
        claim = self.reserve(3).data
        self.as_user(self.admin).post(f"/api/finance/redemption/reject/{claim['id']}")
        self.resident.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual((self.resident.points, self.item.stock), (100, 10))
        self.assertEqual(self.reserve(3).status_code, 201)

    def test_release_refused_if_points_dropped_below_cost(self):
        claim = self.reserve(3).data
        User.objects.filter(pk=self.resident.pk).update(points=50)
        response = self.as_user(self.admin).post(f"/api/finance/redemption/approve/{claim['id']}")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Redemption.objects.get(pk=claim['id']).status, 'Pending')


class ClaimSearchTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.resident.first_name, self.resident.last_name = 'Juan', 'Dela Cruz'
        self.resident.save()
        self.other_resident.first_name, self.other_resident.last_name = 'Maria', 'Santos'
        self.other_resident.save()
        item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=10, stock=10)
        self.juan = Redemption.objects.create(user=self.resident, reward=item, item_name='Rice 1kg', points_spent=10,
                                              status='Claimed', claimed_at=timezone.now() - timedelta(days=10))
        self.maria = Redemption.objects.create(user=self.other_resident, reward=item, item_name='Rice 1kg', points_spent=10,
                                               status='Claimed', claimed_at=timezone.now())
        Redemption.objects.create(user=self.resident, reward=item, item_name='Rice 1kg', points_spent=10)

    def search(self, query):
        return [c['id'] for c in self.as_user(self.admin).get(f'/api/finance/redemption/history{query}').data]

    def test_released_only(self):
        self.assertEqual(sorted(self.search('?status=Claimed')), sorted([self.juan.id, self.maria.id]))

    def test_by_resident_name(self):
        self.assertEqual(self.search('?status=Claimed&q=dela cruz'), [self.juan.id])
        self.assertEqual(self.search('?status=Claimed&q=maria'), [self.maria.id])

    def test_by_release_date(self):
        today = timezone.localdate().isoformat()
        self.assertEqual(self.search(f'?status=Claimed&start={today}&end={today}'), [self.maria.id])

    def test_bad_range(self):
        response = self.as_user(self.admin).get('/api/finance/redemption/history?start=2026-05-01&end=2026-01-01')
        self.assertEqual(response.status_code, 400)

    def test_residents_only_see_their_own(self):
        ids = [c['id'] for c in self.as_user(self.other_resident).get('/api/finance/redemption/history').data]
        self.assertEqual(ids, [self.maria.id])


class EventReportTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.beach = Event.objects.create(category=EventCategory.objects.get(name='Coastal Cleanup'), title='Beach cleanup',
                                          description='x', location='Bay', date='2026-03-01', time='07:00',
                                          organizer=self.admin, barangay=brgy('Santa Monica'), points_reward=10)
        self.trees = Event.objects.create(category=EventCategory.objects.get(name='Tree Planting'), title='Mangrove planting',
                                          description='x', location='Hill', date='2026-06-01', time='07:00',
                                          organizer=self.admin, barangay=brgy('Santa Monica'), points_reward=20, status='completed')
        Event.objects.create(category=general(), title='Elsewhere', description='x', location='x', date='2026-06-01',
                             time='07:00', organizer=self.admin, barangay=brgy('Tiniguiban'))
        Participation.objects.create(user=self.resident, event=self.trees, status='attended')
        Participation.objects.create(user=self.other_resident, event=self.trees)

    def report(self, query=''):
        return self.as_user(self.admin).get(f'/api/reports/events{query}')

    def test_lists_only_own_barangay_with_counts(self):
        data = self.report().data
        self.assertEqual([e['title'] for e in data['events']], ['Mangrove planting', 'Beach cleanup'])
        trees = data['events'][0]
        self.assertEqual((trees['registered'], trees['attended'], trees['attendance_rate'], trees['points_given']), (2, 1, 50.0, 20))
        self.assertEqual(data['totals']['events'], 2)

    def test_search_filters(self):
        self.assertEqual([e['title'] for e in self.report('?q=beach').data['events']], ['Beach cleanup'])
        self.assertEqual([e['title'] for e in self.report('?category=Tree Planting').data['events']], ['Mangrove planting'])
        self.assertEqual([e['title'] for e in self.report('?status=completed').data['events']], ['Mangrove planting'])
        self.assertEqual([e['title'] for e in self.report('?start=2026-02-01&end=2026-03-31').data['events']], ['Beach cleanup'])

    def test_excel_export(self):
        import openpyxl
        from io import BytesIO
        response = self.report('?q=mangrove&export=xlsx')
        self.assertEqual(response.status_code, 200)
        book = openpyxl.load_workbook(BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['Summary', 'Events'])
        self.assertEqual(book['Events']['A2'].value, 'Mangrove planting')

    def test_residents_cannot_view(self):
        self.assertEqual(self.as_user(self.resident).get('/api/reports/events').status_code, 403)


class RewardQuantityTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Load 10', points_cost=20, stock=5, max_per_claim=3)

    def redeem(self, quantity):
        return self.as_user(self.resident).post('/api/finance/redemption/request',
                                                {'incentive_id': self.item.id, 'quantity': quantity}, format='json')

    def test_quantity_charges_and_restocks(self):
        response = self.redeem(3)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['quantity'], 3)
        self.resident.refresh_from_db(); self.item.refresh_from_db()
        self.assertEqual((self.resident.points, self.item.stock), (100, 2))
        self.as_user(self.admin).post(f"/api/finance/redemption/reject/{response.data['id']}")
        self.resident.refresh_from_db(); self.item.refresh_from_db()
        self.assertEqual((self.resident.points, self.item.stock), (100, 5))

    def test_over_max_per_claim_rejected(self):
        self.assertEqual(self.redeem(4).status_code, 400)

    def test_cannot_exceed_stock_or_go_below_one(self):
        Incentive.objects.filter(pk=self.item.pk).update(stock=2)
        self.assertEqual(self.redeem(3).status_code, 400)
        self.assertEqual(self.redeem(0).status_code, 400)

    def test_admin_sets_max_per_claim(self):
        response = self.as_user(self.admin).put(f'/api/incentives/{self.item.id}', {'max_per_claim': 5}, format='json')
        self.assertEqual(response.data['max_per_claim'], 5)


class TitleTests(BaseAPITest):

    def test_title_follows_points(self):
        User.objects.filter(pk=self.resident.pk).update(points=320, title='Budol ng Kalikasan')
        self.resident.refresh_from_db()
        response = self.as_user(self.resident).get('/api/auth/me')
        self.assertEqual(response.data['title'], 'Lodi ng Lupa')

    def test_spending_points_keeps_title(self):
        item = Incentive.objects.create(barangay=brgy('Santa Monica'), name='Rice 1kg', points_cost=95, stock=5, max_per_claim=1)
        response = self.as_user(self.resident).post('/api/finance/redemption/request',
                                                    {'incentive_id': item.id, 'quantity': 1}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.as_user(self.admin).post(f"/api/finance/redemption/approve/{response.data['id']}")
        self.resident.refresh_from_db()
        me = self.as_user(self.resident).get('/api/auth/me').data
        self.assertEqual((me['points'], me['peak_points'], me['title']), (5, 100, 'Beterano sa Damo'))

    def test_award_raises_peak(self):
        response = self.as_user(self.admin).post(f'/api/auth/users/{self.resident.id}/award-points', {'points': 50}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.resident.refresh_from_db()
        self.assertEqual((self.resident.peak_points, self.resident.title), (150, 'Super Tropikal'))


class PrivateIdImageTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        response = self.client.post('/api/auth/register', {
            'username': 'pedro', 'email': 'pedro@example.com', 'phone_number': '09171234567',
            'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Santa Monica', 'id_image': png_upload(),
            'otp_code': signup_code('pedro@example.com')}, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        self.pedro = User.objects.get(username='pedro')

    def test_id_saved_privately_and_not_exposed(self):
        self.assertTrue(self.pedro.id_image.startswith('private:local:'))
        me = self.as_user(self.pedro).get('/api/auth/me').data
        self.assertNotIn('id_image', me)
        self.assertTrue(me['has_id_image'])

    def test_owner_and_same_barangay_official_can_view(self):
        for viewer in (self.pedro, self.admin):
            response = self.as_user(viewer).get(f'/api/auth/users/{self.pedro.id}/id-image')
            self.assertEqual(response.status_code, 200)
            image = self.client.get(response.data['url'])
            self.assertEqual(image.status_code, 200)
            self.assertEqual(image['Content-Type'], 'image/png')
            self.assertIn('no-store', image['Cache-Control'])

    def test_others_cannot_view(self):
        outsider_admin = User.objects.create_user(
            username='kap_sanjose', password=STRONG_PASSWORD, email='sj@example.com',
            phone_number='+639170000009', role='admin', barangay=brgy('San Jose'), is_verified=True)
        for viewer in (self.other_resident, outsider_admin):
            response = self.as_user(viewer).get(f'/api/auth/users/{self.pedro.id}/id-image')
            self.assertEqual(response.status_code, 403)

    def test_tampered_or_expired_link_rejected(self):
        url = self.as_user(self.pedro).get(f'/api/auth/users/{self.pedro.id}/id-image').data['url']
        self.assertEqual(self.client.get(url + 'x').status_code, 404)
        with override_settings(ID_LINK_SECONDS=-1):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_static_uploads_folder_not_used_for_ids(self):
        self.assertNotIn('static/uploads', self.pedro.id_image)


class OfficialAccountTests(BaseAPITest):

    def test_public_signup_cannot_create_official(self):
        response = self.client.post('/api/auth/register', {
            'username': 'fake.kap', 'email': 'fake@example.com', 'phone_number': '09179990000',
            'first_name': 'Pedro', 'last_name': 'Santos', 'password': STRONG_PASSWORD, 'barangay': 'Santa Monica', 'role': 'admin'}, format='multipart')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username='fake.kap').exists())

    def test_create_official_command(self):
        from django.core.management import call_command
        brgy('San Jose')
        call_command('create_official', username='kap.sanjose', first_name='Jose', last_name='Rizal', email='sj@example.com', phone='09175550000',
                     barangay='San Jose', password=STRONG_PASSWORD, stdout=__import__('io').StringIO())
        official = User.objects.get(username='kap.sanjose')
        self.assertEqual((official.role, official.barangay.name, official.is_verified, official.phone_number),
                         ('admin', 'San Jose', True, '+639175550000'))

    def test_admin_add_form_creates_verified_official(self):
        from .admin import EcoUserCreationForm
        form = EcoUserCreationForm(data={
            'username': 'kap.tiniguiban', 'email': 't@example.com', 'phone_number': '09176660000',
            'role': 'admin', 'barangay': brgy('Tiniguiban').pk, 'password1': STRONG_PASSWORD, 'password2': STRONG_PASSWORD})
        self.assertTrue(form.is_valid(), form.errors)
        official = form.save()
        self.assertTrue(official.is_verified)
        self.assertTrue(official.check_password(STRONG_PASSWORD))


class ReplaceIdTests(BaseAPITest):

    def test_new_id_requires_verification_again(self):
        response = self.as_user(self.resident).post('/api/auth/profile/id-image', {'id_image': png_upload()}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.resident.refresh_from_db()
        self.assertFalse(self.resident.is_verified)
        self.assertTrue(self.resident.id_image.startswith('private:local:'))
        self.assertFalse(response.data['user']['is_verified'])

    def test_old_private_id_is_deleted(self):
        import os
        from django.conf import settings
        client = self.as_user(self.resident)
        client.post('/api/auth/profile/id-image', {'id_image': png_upload()}, format='multipart')
        self.resident.refresh_from_db()
        first = os.path.join(settings.PRIVATE_UPLOAD_DIR, self.resident.id_image.split(':', 2)[2])
        self.assertTrue(os.path.isfile(first))
        client.post('/api/auth/profile/id-image', {'id_image': png_upload('second.png')}, format='multipart')
        self.assertFalse(os.path.isfile(first))

    def test_non_image_rejected_and_officials_blocked(self):
        fake = SimpleUploadedFile('id.png', b'not an image', content_type='image/png')
        self.assertEqual(self.as_user(self.resident).post('/api/auth/profile/id-image', {'id_image': fake}, format='multipart').status_code, 400)
        self.assertEqual(self.as_user(self.admin).post('/api/auth/profile/id-image', {'id_image': png_upload()}, format='multipart').status_code, 400)


class ProfileHistoryAndLeaderboardTests(BaseAPITest):
    def test_my_point_awards(self):
        self.as_user(self.admin).post(f'/api/auth/users/{self.resident.id}/award-points', {'points': 15, 'reason': 'Helped at cleanup'}, format='json')
        awards = self.as_user(self.resident).get('/api/auth/me/point-awards').data
        self.assertEqual([(a['points'], a['reason']) for a in awards], [(15, 'Helped at cleanup')])

    def test_leaderboard_is_own_barangay_only(self):
        User.objects.create_user(username='outsider', password=STRONG_PASSWORD, email='o@example.com',
                                 phone_number='+639170000099', barangay=brgy('San Jose'), points=999)
        names = [u['username'] for u in self.as_user(self.resident).get('/api/events/leaderboard?barangay=All').data]
        self.assertNotIn('outsider', names)


class PasswordStorageTests(BaseAPITest):

    def test_admin_edit_form_cannot_store_plain_password(self):
        from .admin import EcoUserChangeForm
        self.assertNotIn('password', EcoUserChangeForm().fields.keys() - {'password'})
        self.assertTrue(EcoUserChangeForm().fields['password'].disabled)

    def test_model_hashes_plain_text_password(self):
        User.objects.filter(pk=self.admin.pk).update(password='plain-Text#Pass1')
        self.admin.refresh_from_db()
        self.admin.save()
        self.admin.refresh_from_db()
        self.assertNotEqual(self.admin.password, 'plain-Text#Pass1')
        self.assertTrue(self.admin.check_password('plain-Text#Pass1'))

class EventTicketTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.event = self.make_event('Coastal Cleanup', days=1)

    def make_event(self, title, days=1, **extra):
        return Event.objects.create(category=general(), title=title, description='x', location='9.74,118.73',
                                    date=(timezone.now().date() + timedelta(days=days)).isoformat(), time='07:00',
                                    organizer=self.admin, points_reward=25, barangay=brgy('Santa Monica'), **extra)

    def join(self, user, event=None):
        return self.as_user(user).post(f'/api/events/join/{(event or self.event).id}')

    def ticket(self, user, event=None):
        return self.as_user(user).get(f'/api/events/{(event or self.event).id}/ticket').data

    def scan(self, event=None, **payload):
        return self.as_user(self.admin).post(f'/api/events/{(event or self.event).id}/check-in', payload, format='json')

    def test_join_gives_ticket_and_scan_checks_in_once(self):
        self.assertEqual(self.join(self.resident).status_code, 201)
        ticket = self.ticket(self.resident)
        self.assertTrue(ticket['token'].startswith('ECO2:'))
        self.assertRegex(ticket['code'], r'^[A-Z2-9]{4}-[A-Z2-9]{4}$')
        first = self.scan(token=ticket['token'])
        self.assertEqual((first.status_code, first.data['result']), (200, 'checked_in'))
        self.assertEqual(self.scan(token=ticket['token']).data['result'], 'already')
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.points, 125)

    def test_typed_code_works(self):
        self.join(self.resident)
        code = self.ticket(self.resident)['code'].lower()
        response = self.scan(code=code)
        self.assertEqual(response.data['result'], 'checked_in')
        self.assertEqual(Participation.objects.get(user=self.resident, event=self.event).checkin_method, 'code')

    def test_ticket_for_another_event_rejected(self):
        other = self.make_event('Mangrove Planting', days=5)
        self.join(self.resident, other)
        response = self.scan(token=self.ticket(self.resident, other)['token'])
        self.assertEqual(response.data['result'], 'other_event')
        self.assertIn('Mangrove Planting', response.data['message'])

    def test_leaving_cancels_ticket_and_forgery_rejected(self):
        self.join(self.resident)
        token = self.ticket(self.resident)['token']
        self.as_user(self.resident).delete(f'/api/events/leave/{self.event.id}')
        self.assertEqual(self.scan(token=token).data['result'], 'invalid')
        self.assertEqual(self.scan(token=token[:-2] + 'xx').data['result'], 'invalid')
        self.assertEqual(self.scan(code='AAAA-AAAA').data['result'], 'invalid')

    def test_no_ticket_without_joining(self):
        response = self.as_user(self.resident).get(f'/api/events/{self.event.id}/ticket')
        self.assertEqual(response.status_code, 404)

    def test_residents_cannot_scan(self):
        self.join(self.resident)
        response = self.as_user(self.other_resident).post(f'/api/events/{self.event.id}/check-in',
                                                          {'token': self.ticket(self.resident)['token']}, format='json')
        self.assertEqual(response.status_code, 403)

    def test_attendance_excel_report(self):
        import openpyxl
        self.join(self.resident)
        self.join(self.other_resident)
        self.scan(token=self.ticket(self.other_resident)['token'])
        response = self.as_user(self.admin).get(f'/api/events/{self.event.id}/participants/export')
        book = openpyxl.load_workbook(BytesIO(response.content))
        self.assertEqual(book.sheetnames, ['Summary', 'Attendees', 'Did not attend'])
        attendees = list(book['Attendees'].values)
        self.assertEqual((attendees[1][1], attendees[1][6], attendees[1][7]), ('maria', 'QR scan', 25))
        self.assertNotIn('Walk-in', attendees[0])
        self.assertEqual(list(book['Did not attend'].values)[1][1], 'juan')
        summary = dict(list(book['Summary'].values)[1:])
        self.assertEqual((summary['Registered (total)'], summary['Attended'], summary['Total points awarded']), (2, 1, 25))


class ParticipantLimitTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.event = Event.objects.create(category=general(), title='Small drive', description='x', location='9.74,118.73',
                                          date=(timezone.now().date() + timedelta(days=2)).isoformat(), time='07:00',
                                          organizer=self.admin, points_reward=10, barangay=brgy('Santa Monica'), max_participants=1)

    def test_full_event_rejects_more_joins(self):
        self.assertEqual(self.as_user(self.resident).post(f'/api/events/join/{self.event.id}').status_code, 201)
        response = self.as_user(self.other_resident).post(f'/api/events/join/{self.event.id}')
        self.assertEqual((response.status_code, response.data['message']), (400, 'This event is full'))

    def test_leaving_frees_a_spot(self):
        self.as_user(self.resident).post(f'/api/events/join/{self.event.id}')
        self.as_user(self.resident).delete(f'/api/events/leave/{self.event.id}')
        self.assertEqual(self.as_user(self.other_resident).post(f'/api/events/join/{self.event.id}').status_code, 201)

    def test_events_list_shows_count_and_limit(self):
        self.as_user(self.resident).post(f'/api/events/join/{self.event.id}')
        row = self.as_user(self.resident).get('/api/events/').data[0]
        self.assertEqual((row['participants_count'], row['max_participants']), (1, 1))

    def test_create_with_limit_and_lowering_rules(self):
        data = {'title': 'Big drive', 'description': 'x', 'location': '9.7,118.7', 'time': '07:00', 'points_reward': 10,
                'category': 'Tree Planting', 'date': (timezone.now().date() + timedelta(days=3)).isoformat(), 'max_participants': 30}
        created = self.as_user(self.admin).post('/api/events/', data, format='json')
        self.assertEqual(created.data['max_participants'], 30)
        unlimited = self.as_user(self.admin).post('/api/events/', {**data, 'max_participants': ''}, format='json')
        self.assertIsNone(unlimited.data['max_participants'])
        self.as_user(self.resident).post(f'/api/events/join/{self.event.id}')
        response = self.as_user(self.admin).put(f'/api/events/{self.event.id}', {'max_participants': 0}, format='json')
        self.assertIsNone(response.data['max_participants'])


class FinishEventTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.event = Event.objects.create(category=general(), title='Drive', description='x', location='9.74,118.73',
                                          date=(timezone.now().date() + timedelta(days=1)).isoformat(), time='07:00',
                                          organizer=self.admin, points_reward=20, barangay=brgy('Santa Monica'))
        self.as_user(self.resident).post(f'/api/events/join/{self.event.id}')

    def finish(self, action='finish', user=None):
        return self.as_user(user or self.admin).post(f'/api/events/{self.event.id}/status', {'action': action}, format='json')

    def test_finished_event_is_locked(self):
        response = self.finish()
        self.assertEqual((response.status_code, response.data['event']['status']), (200, 'completed'))
        join = self.as_user(self.other_resident).post(f'/api/events/join/{self.event.id}')
        self.assertEqual(join.status_code, 400)
        leave = self.as_user(self.resident).delete(f'/api/events/leave/{self.event.id}')
        self.assertEqual(leave.status_code, 400)
        token = self.as_user(self.resident).get(f'/api/events/{self.event.id}/ticket').data['token']
        scan = self.as_user(self.admin).post(f'/api/events/{self.event.id}/check-in', {'token': token}, format='json')
        self.assertEqual(scan.data['result'], 'finished')
        p = Participation.objects.get(user=self.resident, event=self.event)
        self.assertEqual(self.as_user(self.admin).post(f'/api/events/verify/{p.id}').status_code, 400)

    def test_reopen_allows_joining_again(self):
        self.finish()
        self.assertEqual(self.finish('reopen').data['event']['status'], 'upcoming')
        self.assertEqual(self.as_user(self.other_resident).post(f'/api/events/join/{self.event.id}').status_code, 201)

    def test_only_officials_can_finish(self):
        self.assertEqual(self.finish(user=self.resident).status_code, 403)
        self.assertEqual(self.finish(action='explode').status_code, 400)


class StatisticsReportTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        self.old = Event.objects.create(category=general(), title='Old drive', description='x', location='9.74,118.73', date='2026-01-10',
                                        time='07:00', organizer=self.admin, barangay=brgy('Santa Monica'), points_reward=10)
        self.new = Event.objects.create(category=general(), title='New drive', description='x', location='9.74,118.73', date='2026-06-10',
                                        time='07:00', organizer=self.admin, barangay=brgy('Santa Monica'), points_reward=20)
        Event.objects.create(category=general(), title='Other barangay', description='x', location='9.7,118.7', date='2026-06-10',
                             time='07:00', organizer=self.admin, barangay=brgy('San Jose'), points_reward=5)
        Participation.objects.create(user=self.resident, event=self.new, status='attended')

    def workbook(self, query=''):
        import openpyxl
        from io import BytesIO
        response = self.as_user(self.admin).get(f'/api/reports/statistics{query}')
        self.assertEqual(response.status_code, 200)
        return openpyxl.load_workbook(BytesIO(response.content))

    def summary(self, book):
        return {row[0]: row[1] for row in book['Summary'].iter_rows(min_row=2, values_only=True) if row[0]}

    def test_overall_report_has_every_section(self):
        book = self.workbook()
        self.assertEqual(book.sheetnames, ['Summary', 'Event categories', 'Events', 'Attendance', 'New residents',
                                           'Bonus points', 'Reward claims', 'Rewards catalog', 'Transfers', 'Leaderboard'])
        summary = self.summary(book)
        self.assertEqual(summary['Period'], 'Overall (since the system started)')
        self.assertEqual(summary['Events in period'], 2)
        self.assertEqual(summary['Points earned from events'], 20)

    def test_date_range_filters_events(self):
        summary = self.summary(self.workbook('?start=2026-01-01&end=2026-01-31'))
        self.assertEqual(summary['Period'], '2026-01-01 to 2026-01-31')
        self.assertEqual((summary['Events in period'], summary['Attended']), (1, 0))

    def test_bad_range_rejected(self):
        response = self.as_user(self.admin).get('/api/reports/statistics?start=2026-05-01&end=2026-01-01')
        self.assertEqual(response.status_code, 400)

    def test_residents_cannot_download(self):
        self.assertEqual(self.as_user(self.resident).get('/api/reports/statistics').status_code, 403)


class PeriodReportTests(BaseAPITest):

    def setUp(self):
        super().setUp()
        from .models import PointAward, TransferRequest
        home = brgy('Santa Monica')
        today = timezone.localdate()
        self.week_start = str(today - timedelta(days=6))
        self.today = str(today)
        self.rice = Incentive.objects.create(barangay=home, name='Rice 5kg', points_cost=30, stock=8)
        self.soap = Incentive.objects.create(barangay=home, name='Soap', points_cost=10, stock=0)
        Redemption.objects.create(user=self.resident, reward=self.rice, item_name='Rice 5kg', quantity=2,
                                  points_spent=60, status='Claimed', claimed_at=timezone.now(), claimed_by=self.admin)
        Redemption.objects.create(user=self.other_resident, reward=self.rice, item_name='Rice 5kg', quantity=1,
                                  points_spent=30)
        recent = Event.objects.create(category=general(), title='Beach drive', description='x', location='9.74,118.73',
                                      date=today, time='07:00', organizer=self.admin, barangay=home, points_reward=25)
        old = Event.objects.create(category=general(), title='Old drive', description='x', location='9.74,118.73',
                                   date=today - timedelta(days=60), time='07:00', organizer=self.admin, barangay=home,
                                   points_reward=50)
        Participation.objects.create(user=self.other_resident, event=recent, status='attended', attended_at=timezone.now())
        Participation.objects.create(user=self.resident, event=old, status='attended',
                                     attended_at=timezone.now() - timedelta(days=60))
        PointAward.objects.create(user=self.resident, awarded_by=self.admin, points=5)
        mover = User.objects.create_user(username='pedro', password=STRONG_PASSWORD, phone_number='+639170000009',
                                         role='resident', barangay=brgy('San Jose'), is_verified=True)
        TransferRequest.objects.create(user=mover, source_barangay=brgy('San Jose'), target_barangay=home,
                                       status='Approved', decided_by=self.admin, decided_at=timezone.now())

    def book(self, endpoint, query=''):
        import openpyxl
        response = self.as_user(self.admin).get(f'/api/reports/{endpoint}{query}')
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertIn('attachment', response['Content-Disposition'])
        return openpyxl.load_workbook(BytesIO(response.content))

    def rows(self, sheet):
        values = list(sheet.iter_rows(values_only=True))
        return [dict(zip(values[0], row)) for row in values[1:]]

    def weekly(self):
        return f'?start={self.week_start}&end={self.today}'

    def test_inventory_quantities_and_search(self):
        items = {r['Reward']: r for r in self.rows(self.book('inventory', self.weekly())['Inventory'])}
        self.assertEqual(items['Rice 5kg']['Quantity released'], 2)
        self.assertEqual(items['Rice 5kg']['Quantity reserved (waiting)'], 1)
        self.assertEqual(items['Soap']['Stock status'], 'Out of stock')
        searched = self.rows(self.book('inventory', '?q=soap')['Inventory'])
        self.assertEqual([r['Reward'] for r in searched], ['Soap'])

    def test_activity_report_filters_by_period_search_and_sort(self):
        weekly = self.rows(self.book('activity', self.weekly())['Activity log'])
        self.assertEqual([r['Event'] for r in weekly], ['Beach drive'])
        sorted_rows = self.rows(self.book('activity', '?sort=name_desc')['Activity log'])
        self.assertEqual([r['Username'] for r in sorted_rows], ['maria', 'juan'])
        searched = self.rows(self.book('activity', '?q=juan')['Activity log'])
        self.assertEqual([r['Username'] for r in searched], ['juan'])

    def test_leaderboard_ranks_by_points_earned_in_period(self):
        ranked = self.rows(self.book('leaderboard', self.weekly())['Leaderboard'])
        self.assertEqual((ranked[0]['Username'], ranked[0]['Points earned in period']), ('maria', 25))
        self.assertEqual((ranked[1]['Username'], ranked[1]['Points earned in period']), ('juan', 5))

    def test_claims_report_has_per_reward_totals(self):
        book = self.book('claims', self.weekly())
        self.assertEqual(len(self.rows(book['Reward claims'])), 2)
        per_reward = self.rows(book['Per reward'])[0]
        self.assertEqual((per_reward['Reward'], per_reward['Quantity'], per_reward['Released']), ('Rice 5kg', 3, 2))

    def test_transfer_report_logs_decision_time(self):
        rows = self.rows(self.book('transfers', self.weekly())['Transfer history'])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['Status'], rows[0]['Direction']), ('Approved', 'Into this barangay'))
        self.assertTrue(rows[0]['Decided on'])
        self.assertEqual(self.rows(self.book('transfers', '?q=nobody')['Transfer history']), [])

    def test_statistics_catalog_lists_item_quantities(self):
        catalog = {r['Reward']: r for r in self.rows(self.book('statistics')['Rewards catalog'])}
        self.assertEqual(catalog['Rice 5kg']['Quantity in stock'], 8)
        self.assertEqual(catalog['Rice 5kg']['Quantity released in period'], 2)

    def test_bad_dates_and_residents_rejected(self):
        client = self.as_user(self.admin)
        self.assertEqual(client.get('/api/reports/leaderboard?start=2026-05-01&end=2026-01-01').status_code, 400)
        for endpoint in ('inventory', 'activity', 'leaderboard', 'claims', 'transfers'):
            self.assertEqual(self.as_user(self.resident).get(f'/api/reports/{endpoint}').status_code, 403, endpoint)
