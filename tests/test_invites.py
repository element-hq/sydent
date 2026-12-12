import inspect
from unittest.mock import Mock, patch

from twisted.internet import defer
from twisted.trial import unittest
from twisted.web.client import Response

from sydent.db.invite_tokens import JoinTokenStore
from sydent.http.httpclient import FederationHttpClient
from sydent.http.servlets.store_invite_servlet import StoreInviteServlet
from tests.utils import make_request, make_sydent


class ThreepidInvitesTestCase(unittest.TestCase):
    """Tests features related to storing and delivering 3PID invites."""

    def setUp(self):
        # Create a new sydent
        config = {
            "email": {
                # Used by test_invited_email_address_obfuscation
                "email.third_party_invite_username_obfuscate_characters": "6",
                "email.third_party_invite_domain_obfuscate_characters": "8",
                "email.third_party_invite_keyword_blocklist": "evil\nbad\nhttps://",
            },
        }
        self.sydent = make_sydent(test_config=config)

    def test_delete_on_bind(self):
        """Tests that 3PID invite tokens are deleted upon delivery after a successful
        bind.
        """
        self.sydent.run()

        # The 3PID we're working with.
        medium = "email"
        address = "john@example.com"

        # Mock post_json_get_nothing so the /onBind call doesn't fail.
        async def post_json_get_nothing(uri, post_json, opts):
            return Response((b"HTTP", 1, 1), 200, b"OK", None, None)

        FederationHttpClient.post_json_get_nothing = Mock(
            side_effect=post_json_get_nothing,
        )

        # Manually insert an invite token, we'll check later that it's been deleted.
        join_token_store = JoinTokenStore(self.sydent)
        join_token_store.storeToken(
            medium,
            address,
            "!someroom:example.com",
            "@jane:example.com",
            "sometoken",
        )

        # Make sure the token still exists and can be retrieved.
        tokens = join_token_store.getTokens(medium, address)
        self.assertEqual(len(tokens), 1, tokens)

        # Bind the 3PID
        self.sydent.threepidBinder.addBinding(
            medium,
            address,
            "@john:example.com",
        )

        # Give Sydent some time to call /onBind and delete the token.
        self.sydent.reactor.advance(1000)

        cur = self.sydent.db.cursor()

        # Manually retrieve the tokens for this 3PID. We don't use getTokens because it
        # filters out sent tokens, so would return nothing even if the token hasn't been
        # deleted.
        res = cur.execute(
            "SELECT medium, address, room_id, sender, token FROM invite_tokens"
            " WHERE medium = ? AND address = ?",
            (
                medium,
                address,
            ),
        )
        rows = res.fetchall()

        # Check that we didn't get any result.
        self.assertEqual(len(rows), 0, rows)

    def test_invited_email_address_obfuscation(self):
        """Test that email addresses included in third-party invites are properly
        obfuscated according to the relevant config options
        """
        store_invite_servlet = StoreInviteServlet(self.sydent)

        email_address = "1234567890@1234567890.com"
        redacted_address = store_invite_servlet.redact_email_address(email_address)

        self.assertEqual(redacted_address, "123456...@12345678...")

        # Even short addresses are redacted
        short_email_address = "1@1.com"
        redacted_address = store_invite_servlet.redact_email_address(
            short_email_address
        )

        self.assertEqual(redacted_address, "...@1...")

    def test_third_party_invite_keyword_block_works(self):
        invite_config = {
            "medium": "email",
            "address": "foo@example.com",
            "room_id": "!bar",
            "sender": "@foo:example.com",
            "room_name": "This is an EVIL room name.",
        }
        request, channel = make_request(
            self.sydent.reactor,
            self.sydent.clientApiHttpServer.factory,
            "POST",
            "/_matrix/identity/api/v1/store-invite",
            invite_config,
        )
        self.assertEqual(channel.code, 403)

    def test_third_party_invite_keyword_blocklist_exempts_web_client_location_url(
        self,
    ):
        invite_config = {
            "medium": "email",
            "address": "foo@example.com",
            "room_id": "!bar",
            "sender": "@foo:example.com",
            "room_name": "This is a fine room name.",
            "org.matrix.web_client_location": "https://example.com",
        }

        # don't actually send the email
        with patch("sydent.util.emailutils.smtplib") as smtplib:
            request, channel = make_request(
                self.sydent.reactor,
                self.sydent.clientApiHttpServer.factory,
                "POST",
                "/_matrix/identity/api/v1/store-invite",
                invite_config,
            )
        self.assertEqual(channel.code, 200)
        smtp = smtplib.SMTP.return_value
        # but make sure we did try to send it
        smtp.sendmail.assert_called_once()

    def _get_invite_token_rows(self, medium: str, address: str):
        cur = self.sydent.db.cursor()
        res = cur.execute(
            "SELECT medium, address, room_id, sender, token FROM invite_tokens"
            " WHERE medium = ? AND address = ?",
            (medium, address),
        )
        return res.fetchall()

    def _assert_onbind_calls(self, calls, medium: str, address: str, mxid: str) -> None:
        for call in calls:
            uri, payload, _opts = call.args
            self.assertTrue(uri.endswith("/_matrix/federation/v1/3pid/onbind"), uri)
            self.assertEqual(payload["medium"], medium)
            self.assertEqual(payload["address"], address)
            self.assertEqual(payload["mxid"], mxid)
            self.assertEqual(len(payload["invites"]), 1)

    def test_onbind_backoff_retries_network_error_and_http_error_then_succeeds(self):
        """Tests that /onBind retries network exceptions and non-200 responses with
        exponential backoff and deletes tokens only after HTTP 200.
        """
        self.assertTrue(self.sydent.config.general.delete_tokens_on_bind)
        self.sydent.run()

        medium = "email"
        address = "john@example.com"
        mxid = "@john:example.com"

        outcomes = iter(
            [
                ConnectionError("connection failed"),
                Response((b"HTTP", 1, 1), 500, b"Internal Server Error", None, None),
                Response((b"HTTP", 1, 1), 200, b"OK", None, None),
            ]
        )

        async def post_json_get_nothing(uri, post_json, opts):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        join_token_store = JoinTokenStore(self.sydent)
        join_token_store.storeToken(
            medium,
            address,
            "!someroom:example.com",
            "@jane:example.com",
            "sometoken",
        )

        with patch.object(
            FederationHttpClient,
            "post_json_get_nothing",
            side_effect=post_json_get_nothing,
        ) as post_mock:
            self.sydent.threepidBinder.addBinding(medium, address, mxid)

            # Attempt 0 happens immediately and fails with ConnectionError.
            self.assertEqual(post_mock.call_count, 1)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Attempt 1 is scheduled after 2^0 = 1s.
            self.sydent.reactor.advance(0.99)
            self.assertEqual(post_mock.call_count, 1)

            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 2)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Attempt 2 is scheduled after 2^1 = 2s (3s cumulative).
            self.sydent.reactor.advance(1.99)
            self.assertEqual(post_mock.call_count, 2)

            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 3)

        # Token is deleted only after HTTP 200 succeeds.
        self.assertEqual(len(self._get_invite_token_rows(medium, address)), 0)
        self._assert_onbind_calls(post_mock.call_args_list, medium, address, mxid)

    def test_onbind_retries_non_200_response_with_backoff(self):
        """Tests that a non-200 /onBind response triggers a backoff retry and preserves
        the invite token until HTTP 200 is received.
        """
        self.assertTrue(self.sydent.config.general.delete_tokens_on_bind)
        self.sydent.run()

        medium = "email"
        address = "john@example.com"
        mxid = "@john:example.com"

        outcomes = iter(
            [
                Response((b"HTTP", 1, 1), 503, b"Service Unavailable", None, None),
                Response((b"HTTP", 1, 1), 200, b"OK", None, None),
            ]
        )

        async def post_json_get_nothing(uri, post_json, opts):
            return next(outcomes)

        join_token_store = JoinTokenStore(self.sydent)
        join_token_store.storeToken(
            medium,
            address,
            "!someroom:example.com",
            "@jane:example.com",
            "sometoken",
        )

        with patch.object(
            FederationHttpClient,
            "post_json_get_nothing",
            side_effect=post_json_get_nothing,
        ) as post_mock:
            self.sydent.threepidBinder.addBinding(medium, address, mxid)

            self.assertEqual(post_mock.call_count, 1)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            self.sydent.reactor.advance(0.99)
            self.assertEqual(post_mock.call_count, 1)

            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 2)

        self.assertEqual(len(self._get_invite_token_rows(medium, address)), 0)
        self._assert_onbind_calls(post_mock.call_args_list, medium, address, mxid)

    def test_onbind_repeated_failures_follow_exponential_backoff(self):
        """Tests consecutive /onBind failures follow 2^attempt delays (1s, 2s, 4s) and
        keep the invite token stored across failures.
        """
        self.sydent.run()

        medium = "email"
        address = "john@example.com"
        mxid = "@john:example.com"

        outcomes = iter(
            [
                Response((b"HTTP", 1, 1), 500, b"Internal Server Error", None, None),
                ConnectionError("temporary network failure"),
                Response((b"HTTP", 1, 1), 502, b"Bad Gateway", None, None),
                Response((b"HTTP", 1, 1), 503, b"Service Unavailable", None, None),
            ]
        )

        async def post_json_get_nothing(uri, post_json, opts):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        join_token_store = JoinTokenStore(self.sydent)
        join_token_store.storeToken(
            medium,
            address,
            "!someroom:example.com",
            "@jane:example.com",
            "sometoken",
        )

        existing_calls = set(self.sydent.reactor.getDelayedCalls())

        with patch.object(
            FederationHttpClient,
            "post_json_get_nothing",
            side_effect=post_json_get_nothing,
        ) as post_mock:
            self.sydent.threepidBinder.addBinding(medium, address, mxid)

            # Attempt 0 at t = 0s
            self.assertEqual(post_mock.call_count, 1)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Attempt 1 after +1s (2^0)
            self.sydent.reactor.advance(0.99)
            self.assertEqual(post_mock.call_count, 1)
            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 2)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Attempt 2 after +2s (2^1, cumulative 3s)
            self.sydent.reactor.advance(1.99)
            self.assertEqual(post_mock.call_count, 2)
            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 3)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Attempt 3 after +4s (2^2, cumulative 7s)
            self.sydent.reactor.advance(3.99)
            self.assertEqual(post_mock.call_count, 3)
            self.sydent.reactor.advance(0.01)
            self.assertEqual(post_mock.call_count, 4)
            self.assertEqual(len(self._get_invite_token_rows(medium, address)), 1)

            # Cancel only the pending +8s retry scheduled by this test and close its _notify coroutine.
            new_calls = [
                call
                for call in self.sydent.reactor.getDelayedCalls()
                if call not in existing_calls and call.func is defer.ensureDeferred
            ]
            self.assertEqual(len(new_calls), 1)
            (delayed_call,) = new_calls
            self.assertEqual(len(delayed_call.args), 1)
            coro = delayed_call.args[0]
            self.assertTrue(inspect.iscoroutine(coro))
            self.assertEqual(
                getattr(coro, "__qualname__", ""), "ThreepidBinder._notify"
            )
            coro.close()
            delayed_call.cancel()


class ThreepidInvitesNoDeleteTestCase(unittest.TestCase):
    """Test that invite tokens are not deleted when that is disabled."""

    def setUp(self):
        # Create a new sydent
        config = {"general": {"delete_tokens_on_bind": "false"}}
        self.sydent = make_sydent(test_config=config)

    def test_no_delete_on_bind(self):
        self.sydent.run()

        # The 3PID we're working with.
        medium = "email"
        address = "john@example.com"

        # Mock post_json_get_nothing so the /onBind call doesn't fail.
        async def post_json_get_nothing(uri, post_json, opts):
            return Response((b"HTTP", 1, 1), 200, b"OK", None, None)

        FederationHttpClient.post_json_get_nothing = Mock(
            side_effect=post_json_get_nothing,
        )

        # Manually insert an invite token, we'll check later that it's been deleted.
        join_token_store = JoinTokenStore(self.sydent)
        join_token_store.storeToken(
            medium,
            address,
            "!someroom:example.com",
            "@jane:example.com",
            "sometoken",
        )

        # Make sure the token still exists and can be retrieved.
        tokens = join_token_store.getTokens(medium, address)
        self.assertEqual(len(tokens), 1, tokens)

        # Bind the 3PID
        self.sydent.threepidBinder.addBinding(
            medium,
            address,
            "@john:example.com",
        )

        # Give Sydent some time to call /onBind and delete the token.
        self.sydent.reactor.advance(1000)

        cur = self.sydent.db.cursor()

        # Manually retrieve the tokens for this 3PID. We don't use getTokens because it
        # filters out sent tokens, so would return nothing even if the token hasn't been
        # deleted.
        res = cur.execute(
            "SELECT medium, address, room_id, sender, token FROM invite_tokens"
            " WHERE medium = ? AND address = ?",
            (
                medium,
                address,
            ),
        )
        rows = res.fetchall()

        # Check that we didn't get any result.
        self.assertEqual(len(rows), 1, rows)
