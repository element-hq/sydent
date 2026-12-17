# Copyright 2019-2025 New Vector Ltd.
#
# SPDX-License-Identifier: AGPL-3.0-only OR LicenseRef-Element-Commercial
# Please see LICENSE files in the repository root for full details.
#
# Originally licensed under the Apache License, Version 2.0:
# <http://www.apache.org/licenses/LICENSE-2.0>.
import logging
from typing import Callable

from OpenSSL import SSL
from service_identity import CertificateError, VerificationError
from service_identity.pyopenssl import verify_hostname, verify_ip_address
from twisted.internet import ssl
from twisted.internet.abstract import isIPAddress, isIPv6Address
from twisted.internet.interfaces import IOpenSSLClientConnectionCreator
from twisted.protocols.tls import TLSMemoryBIOProtocol
from twisted.python.failure import Failure
from zope.interface import implementer

logger = logging.getLogger(__name__)

F = Callable[[SSL.Connection, int, int], None]


def _tolerateErrors(wrapped: F) -> F:
    """
    Wrap up an info_callback for pyOpenSSL so that if something goes wrong
    the error is immediately logged and the connection is dropped if possible.
    This is a copy of twisted.internet._sslverify._tolerateErrors. For
    documentation, see the twisted documentation.
    """

    def infoCallback(connection: SSL.Connection, where: int, ret: int) -> None:
        try:
            return wrapped(connection, where, ret)
        except BaseException:
            f = Failure()
            logger.exception("Error during info_callback")
            connection.get_app_data().failVerification(f)

    return infoCallback


def _idnaBytes(text: str) -> bytes:
    """
    Convert some text typed by a human into some ASCII bytes. This is a
    copy of twisted.internet._idna._idnaBytes. For documentation, see the
    twisted documentation.
    """
    try:
        import idna
    except ImportError:
        return text.encode("idna")
    else:
        return idna.encode(text)


@implementer(IOpenSSLClientConnectionCreator)
class ClientTLSOptions:
    """
    Client creator for TLS. This is based on
    twisted.internet._sslverify.ClientTLSOptions, but takes an existing OpenSSL
    context and only verifies the certificate's identity when `verify_certs` is
    True. For documentation, see the twisted documentation.
    """

    def __init__(self, hostname: str, ctx: SSL.Context, verify_certs: bool):
        self._ctx = ctx
        self._verify_certs = verify_certs

        if isIPAddress(hostname) or isIPv6Address(hostname):
            self._hostnameBytes = hostname.encode("ascii")
            self._is_ip_address = True
        else:
            self._hostnameBytes = _idnaBytes(hostname)
            self._is_ip_address = False
        self._hostname_ascii = self._hostnameBytes.decode("ascii")

        ctx.set_info_callback(_tolerateErrors(self._identityVerifyingInfoCallback))

    def clientConnectionForTLS(
        self, tlsProtocol: TLSMemoryBIOProtocol
    ) -> SSL.Connection:
        context = self._ctx
        connection = SSL.Connection(context, None)
        connection.set_app_data(tlsProtocol)
        return connection

    def _identityVerifyingInfoCallback(
        self, connection: SSL.Connection, where: int, ret: int
    ) -> None:
        # Literal IPv4 and IPv6 addresses are not permitted
        # as host names according to the RFCs
        if where & SSL.SSL_CB_HANDSHAKE_START and not self._is_ip_address:
            connection.set_tlsext_host_name(self._hostnameBytes)
        elif where & SSL.SSL_CB_HANDSHAKE_DONE and self._verify_certs:
            try:
                if self._is_ip_address:
                    verify_ip_address(connection, self._hostname_ascii)
                else:
                    verify_hostname(connection, self._hostname_ascii)
            except (CertificateError, VerificationError):
                logger.warning(
                    "Certificate presented by %s does not match its name",
                    self._hostname_ascii,
                )
                connection.get_app_data().failVerification(Failure())


class ClientTLSOptionsFactory:
    """Factory for Twisted ClientTLSOptions that are used to make connections
    to remote servers for federation."""

    def __init__(self, verify_requests: bool):
        self._verify_requests = verify_requests
        if verify_requests:
            self._options = ssl.CertificateOptions(trustRoot=ssl.platformTrust())
        else:
            self._options = ssl.CertificateOptions()

    def get_options(self, host: str) -> ClientTLSOptions:
        # Use _makeContext so that we get a fresh OpenSSL CTX each time.
        return ClientTLSOptions(
            host, self._options._makeContext(), self._verify_requests
        )
