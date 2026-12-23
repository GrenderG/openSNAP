"""Bootstrap-side login, verification, and redirect handlers."""

from collections.abc import Callable
import logging
import socket
import struct

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.decrepit.ciphers import algorithms as decrepit_algorithms
from cryptography.hazmat.primitives.ciphers import Cipher, modes

from opensnap.core.context import HandlerContext
from opensnap.protocol import commands
from opensnap.protocol.constants import (
    BOOTSTRAP_LOGIN_FAIL_REASON_GENERIC,
    BOOTSTRAP_LOGIN_FAIL_REASON_INVALID_PASSWORD,
    FLAG_CHANNEL_BITS,
    FLAG_RESPONSE,
    FOOTER_BYTES_KAGE,
    FOOTER_SIZE,
)
from opensnap.protocol.fields import get_c_string, get_u32
from opensnap.protocol.models import SnapMessage

LOGGER = logging.getLogger('opensnap.core.bootstrap')
# `kkLoginClient` stores the game's title code at this payload offset.
LOGIN_CLIENT_TITLE_CODE_OFFSET = 100


def handle_login_client(context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
    """Handle `kkLoginClient` on the bootstrap endpoint."""

    game_identifier = detect_game_identifier(
        message=message,
        identify_snap_title=context.identify_snap_title,
        games=context.config.server.bootstrap_games,
    )
    if game_identifier is None:
        return []
    login = _get_login_client_raw_name(message.payload)
    if not login:
        LOGGER.warning(
            'Rejecting login-client from %s:%d: could not parse username from payload len=%d.',
            message.endpoint.host,
            message.endpoint.port,
            len(message.payload),
        )
    account = context.accounts.get_by_name(login)
    if account is None:
        LOGGER.warning(
            'Rejecting login-client from %s:%d: account %r was not found.',
            message.endpoint.host,
            message.endpoint.port,
            login,
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
            )
        ]

    game_target = context.config.server.resolve_game_target(game_identifier)
    if game_target is None:
        LOGGER.error(
            (
                'Rejecting login-client from %s:%d: no bootstrap game target '
                'is configured for %r.'
            ),
            message.endpoint.host,
            message.endpoint.port,
            game_identifier,
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
            )
        ]

    kage_variant = _is_kage_bootstrap_variant(message)
    if kage_variant and not account.kage_login_key:
        # KAGE-SDK `kkBootStrapLoginSuccess` decrypts the `0x2d` payload with
        # the password the player typed in game (`kkLoginClient` keeps it at
        # `app+1148`); only the stored KAGE login key can encrypt it.
        LOGGER.warning(
            (
                'Rejecting login-client from %s:%d: account %r has no KAGE login key; '
                "it is stored by one login on the game's signup page."
            ),
            message.endpoint.host,
            message.endpoint.port,
            login,
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
            )
        ]

    handoff = context.handoffs.issue(message.endpoint, account, game_identifier=game_identifier)
    session = context.sessions.adopt(handoff)

    if kage_variant:
        advertised_game_host = _resolve_game_target_host(
            context=context,
            game_identifier=game_identifier,
            target_host=game_target.host,
            client_host=message.endpoint.host,
        )
        success_payload = _build_kage_login_success_payload(
            login_field=login,
            server_host=advertised_game_host,
            server_port=game_target.port,
            key_material=account.kage_login_key,
            login_proof=account.login_proof,
        )
        return [_login_success(context, message, session.session_id, success_payload)]

    else:
        challenge_payload = _build_bootstrap_login_payload(
            magic_key=account.bootstrap_magic_key,
            seed=account.seed,
            login_proof=account.login_proof,
            server_port=context.config.server.bootstrap.port,
            bootstrap_key=context.config.server.bootstrap_key,
        )

    return [
        context.reply(
            message,
            type_flags=FLAG_CHANNEL_BITS,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN,
            payload=challenge_payload,
            session_id=session.session_id,
        )
    ]


def handle_bootstrap_check(context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
    """Handle `kkBootStrapLoginSWAN_CHECK` on the bootstrap endpoint."""

    session = context.sessions.get_by_endpoint(message.endpoint)
    if session is None:
        LOGGER.warning(
            'Rejecting bootstrap check from %s:%d: no session is bound to this endpoint.',
            message.endpoint.host,
            message.endpoint.port,
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
                payload=_build_login_fail_payload(),
            )
        ]

    account = context.accounts.get_by_id(session.user_id)
    if account is None or not _verify_bootstrap_answer(
        payload=message.payload,
        bootstrap_key=context.config.server.bootstrap_key,
        login_proof=account.login_proof,
    ):
        LOGGER.warning(
            'Rejecting bootstrap check from %s:%d: wrong password (payload len=%d).',
            message.endpoint.host,
            message.endpoint.port,
            len(message.payload),
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
                payload=_build_login_fail_payload(reason_code=BOOTSTRAP_LOGIN_FAIL_REASON_INVALID_PASSWORD),
            )
        ]

    game_target = context.config.server.resolve_game_target(session.game_plugin)
    if game_target is None:
        LOGGER.error(
            (
                'Rejecting bootstrap check from %s:%d: no bootstrap game target '
                'is configured for session game %r.'
            ),
            message.endpoint.host,
            message.endpoint.port,
            session.game_plugin,
        )
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_BOOTSTRAP_LOGIN_FAIL,
                payload=_build_login_fail_payload(),
            )
        ]

    advertised_host = _resolve_game_target_host(
        context=context,
        game_identifier=session.game_plugin,
        target_host=game_target.host,
        client_host=message.endpoint.host,
    )
    success_payload = _build_login_success_payload(
        login=session.username,
        server_host=advertised_host,
        server_port=game_target.port,
        bootstrap_key=context.config.server.bootstrap_key,
        login_proof=account.login_proof,
    )
    return [_login_success(context, message, session.session_id, success_payload)]


def _login_success(context: HandlerContext, message: SnapMessage, session_id: int, payload: bytes) -> SnapMessage:
    """Build the login success reply and hand its sequence over to the game server.

    The client drops unreliable packets numbered below the last one it
    accepted, across the move to the game server, so the game server continues
    from the bootstrap's unreliable counter (see `SessionHandoff`). The reply
    itself is reliable when the login request was, and a reliable sequence
    must not be handed over: AM release then drops the game server's first
    unreliable answers (`0x002f5028`).
    """

    reply = context.reply(
        message,
        type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
        command=commands.CMD_BOOTSTRAP_LOGIN_SUCCESS,
        payload=payload,
        session_id=session_id,
    )
    context.handoffs.set_sequence(session_id, context.sessions.get(session_id).sequence_number)
    return reply


def detect_game_identifier(
    *,
    message: SnapMessage,
    identify_snap_title: Callable[[int, int, tuple[str, ...]], tuple[str, str] | None],
    games: tuple[str, ...] = (),
) -> str | None:
    """Return the game a bootstrap login belongs to, or None for an unknown build.

    `games` limits the candidates to the games this bootstrap serves
    (`OPENSNAP_BOOTSTRAP_GAMES`; empty: all).

    Every SN@P title connects to the same bootstrap port (the SDK's
    `kkLoginClient` hardcodes 9090), so the login itself must identify the
    game: the title code the game passes to `kkLoginClient` (payload offset
    100) together with the SDK footer generation.
    """

    if len(message.payload) < LOGIN_CLIENT_TITLE_CODE_OFFSET + 4 or len(message.footer_bytes) != FOOTER_SIZE:
        LOGGER.warning(
            'Dropping login from %s:%d: no SN@P title code (payload %d bytes, footer %d bytes).',
            message.endpoint.host,
            message.endpoint.port,
            len(message.payload),
            len(message.footer_bytes),
        )
        return None
    title_code = get_u32(message.payload, LOGIN_CLIENT_TITLE_CODE_OFFSET)
    footer_marker = struct.unpack('>L', message.footer_bytes)[0]
    identified = identify_snap_title(title_code, footer_marker, games)
    if identified is None:
        LOGGER.warning(
            'Dropping login from %s:%d: SN@P title 0x%04x (footer 0x%08x) is unknown or not served here.',
            message.endpoint.host,
            message.endpoint.port,
            title_code,
            footer_marker,
        )
        return None
    game_identifier, title_name = identified
    LOGGER.info(
        'Login from %s:%d identified as %s; routing to game %r.',
        message.endpoint.host,
        message.endpoint.port,
        title_name,
        game_identifier,
    )
    return game_identifier


def _get_login_client_raw_name(payload: bytes) -> str:
    """Extract the raw login field from `kkLoginClient` payload offset 0."""

    return get_c_string(payload, 0)


def _is_kage_bootstrap_variant(message: SnapMessage) -> bool:
    """Return whether one message uses the KAGE bootstrap payload layout."""

    return message.footer_bytes == FOOTER_BYTES_KAGE


def _encrypt_blowfish_ecb(key: bytes, payload: bytes) -> bytes:
    """Encrypt bytes using Blowfish ECB with zero padding."""

    padded = _pad_block(payload, 8)
    cipher = Cipher(decrepit_algorithms.Blowfish(key), modes.ECB(), backend=default_backend())
    encryptor = cipher.encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def _decrypt_blowfish_ecb(key: bytes, payload: bytes) -> bytes:
    """Decrypt bytes using Blowfish ECB."""

    padded = _pad_block(payload, 8)
    cipher = Cipher(decrepit_algorithms.Blowfish(key), modes.ECB(), backend=default_backend())
    decryptor = cipher.decryptor()
    return decryptor.update(padded) + decryptor.finalize()


def _pad_block(payload: bytes, block_size: int) -> bytes:
    """Pad payload with null bytes up to the next block boundary."""

    missing = (-len(payload)) % block_size
    if missing == 0:
        return payload
    return payload + (b'\x00' * missing)


def _build_bootstrap_login_payload(
    *,
    magic_key: bytes,
    seed: str,
    login_proof: bytes,
    server_port: int,
    bootstrap_key: bytes,
) -> bytes:
    """Build the encrypted standard bootstrap challenge payload."""

    seed_bytes = seed.encode('utf-8')
    magic = _encrypt_blowfish_ecb(magic_key, struct.pack('128s', login_proof))
    challenge = struct.pack(
        '>HHL128s3L128sL',
        0,
        server_port,
        len(seed_bytes),
        seed_bytes,
        len(magic),
        len(magic),
        0,
        magic,
        0,
    )
    return _encrypt_blowfish_ecb(bootstrap_key, challenge)


def _build_kage_login_success_payload(
    *,
    login_field: str,
    key_material: bytes,
    server_host: str,
    server_port: int,
    login_proof: bytes,
) -> bytes:
    """Build direct `0x2d` payload for `SLUS_204.98` bootstrap login success."""

    return _encrypt_blowfish_ecb(
        key_material,
        _pack_login_success(login_field, server_host, server_port, login_proof),
    )


def _pack_login_success(login: str, server_host: str, server_port: int, login_proof: bytes) -> bytes:
    """Pack the clear `0x2d` payload: login, server address, then the login data.

    `kkBootStrapLoginSuccess` copies the login data (length at `+52`, bytes at
    `+60`) into its KICS login struct (`+36` and `+40`), which every KICS login
    sends: Beta1 `0x002e7bc0`, `SLUS_206.42` `0x002ecb24`, MH NA `0x00201874`,
    MH EU `0x001f78d4`, Outbreak F1 v2 `0x001df8b4`, File#2 NA `0x00164e4c`.
    """

    address = socket.inet_aton(server_host)
    header = struct.pack('>40s4s4L', login.encode('utf-8'), address, server_port, server_port, len(login_proof), 0)
    return header + login_proof


def _verify_bootstrap_answer(*, payload: bytes, bootstrap_key: bytes, login_proof: bytes) -> bool:
    """Check whether the client decrypted the challenge, which takes the account's password."""

    clear = _decrypt_blowfish_ecb(bootstrap_key, payload)
    return clear[8:].split(b'\x00', 1)[0] == login_proof


def _build_login_success_payload(
    *,
    login: str,
    server_host: str,
    server_port: int,
    bootstrap_key: bytes,
    login_proof: bytes,
) -> bytes:
    """Build the encrypted bootstrap login-success payload."""

    # `SLUS_206.42` `kkLoginClient` stores the raw login field at `app + 1188`
    # (`strncpy` at `0x002ef58c`), and `kkBootStrapLoginSuccess` compares the
    # decrypted `0x2d` login field against that stored buffer with `strcmp`
    # (`0x002ec7b8..0x002ec7d0`), so the echo is the account name exactly as the
    # signup page saved it as the client's ID.
    return _encrypt_blowfish_ecb(bootstrap_key, _pack_login_success(login, server_host, server_port, login_proof))


def _resolve_game_target_host(
    *,
    context: HandlerContext,
    game_identifier: str,
    target_host: str,
    client_host: str,
) -> str:
    """Resolve the advertised host for the selected game target."""

    configured_host = target_host.strip()
    if configured_host and configured_host not in {'0.0.0.0', '::'}:
        return configured_host

    if game_identifier == context.config.server.game_plugin:
        return _resolve_advertise_host(
            configured_host=context.config.server.game.advertise_host,
            bind_host=context.config.server.game.host,
            client_host=client_host,
        )

    LOGGER.warning(
        (
            'Bootstrap target %r does not define a concrete host; '
            'falling back to 127.0.0.1. Configure OPENSNAP_GAME_SERVER_MAP.'
        ),
        game_identifier,
    )
    return '127.0.0.1'


def _resolve_advertise_host(*, configured_host: str, bind_host: str, client_host: str) -> str:
    """Resolve the host advertised in bootstrap payloads."""

    configured = configured_host.strip()
    if configured and configured not in {'0.0.0.0', '::'}:
        return configured

    bound = bind_host.strip()
    if bound and bound not in {'0.0.0.0', '::'}:
        return bound

    routed = _resolve_local_host_for_client(client_host)
    if routed:
        return routed

    LOGGER.warning(
        (
            'Unable to resolve advertised host from bind=%s for client %s; '
            'falling back to 127.0.0.1. Set the service advertise host to your LAN IP.'
        ),
        bind_host,
        client_host,
    )
    return '127.0.0.1'


def _resolve_local_host_for_client(client_host: str) -> str:
    """Resolve the local IPv4 selected by routing toward one client."""

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((client_host, 9))
            local_host = str(probe.getsockname()[0]).strip()
    except OSError:
        return ''

    if not local_host or local_host in {'0.0.0.0', '::'}:
        return ''
    return local_host


def _build_login_fail_payload(*, reason_code: int = BOOTSTRAP_LOGIN_FAIL_REASON_GENERIC) -> bytes:
    """Build the fixed bootstrap login-failure payload."""

    return struct.pack('>2L', 0, reason_code)
