"""Bootstrap and game server role tests."""

from dataclasses import replace
import tempfile
import unittest

from opensnap.config import GameServerTargetConfig, StorageConfig, default_app_config
from opensnap.core.bootstrap import _encrypt_blowfish_ecb
from opensnap.core.engine import SnapProtocolEngine
from opensnap.plugins.automodellista import AutoModellistaPlugin
from opensnap.protocol import commands
from opensnap.protocol.codec import encode_messages
from opensnap.protocol.constants import FLAG_CHANNEL_BITS, FLAG_RELIABLE
from opensnap.protocol.fields import get_u32
from opensnap.protocol.models import Endpoint, SnapMessage
from tests.support import (
    MONSTER_HUNTER_NA_TITLE_CODE,
    create_accounts,
    kics_login_payload,
    login_client_payload,
    login_proof,
    serving,
)


class ServerRoleTests(unittest.TestCase):
    """Verify the separated bootstrap and game engine roles."""

    def setUp(self) -> None:
        self._temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_directory.cleanup)
        self._config = replace(
            serving(default_app_config(), 'automodellista'),
            storage=StorageConfig(
                backend='sqlite',
                sqlite_path=f'{self._temp_directory.name}/server-roles.sqlite',
            ),
        )
        create_accounts(self._config, 'test')

    def test_bootstrap_session_survives_game_server_startup_and_rebinds_endpoint(self) -> None:
        bootstrap_engine = SnapProtocolEngine(config=self._config, role='bootstrap')
        bootstrap_endpoint = Endpoint(host='127.0.0.1', port=50010)

        login_request = SnapMessage(
            endpoint=bootstrap_endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )
        login_result = bootstrap_engine.handle_datagram(_encode(login_request), bootstrap_endpoint)
        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)

        session_id = login_result.messages[0].session_id
        check_request = SnapMessage(
            endpoint=bootstrap_endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=1,
            acknowledge_number=0,
            payload=_build_valid_bootstrap_check_payload(
                self._config.server.bootstrap_key,
                login_proof('test'),
            ),
        )
        check_result = bootstrap_engine.handle_datagram(_encode(check_request), bootstrap_endpoint)
        self.assertFalse(check_result.errors)
        self.assertEqual(check_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_SUCCESS)

        game_engine = SnapProtocolEngine(
            config=self._config,
            plugin=AutoModellistaPlugin(),
            role='game',
        )
        game_endpoint = Endpoint(host='127.0.0.1', port=50011)
        team_payload = bytearray(kics_login_payload('test'))
        team_payload[0x128:0x12F] = b'team-a\x00'
        kics_request = SnapMessage(
            endpoint=game_endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS,
            session_id=session_id,
            sequence_number=2,
            acknowledge_number=0,
            payload=bytes(team_payload),
        )
        kics_result = game_engine.handle_datagram(_encode(kics_request), game_endpoint)

        self.assertFalse(kics_result.errors)
        self.assertEqual(len(kics_result.messages), 1)
        self.assertEqual(kics_result.messages[0].command, commands.CMD_RESULT_LOGIN_TO_KICS)
        rebound_session = game_engine._sessions.get(session_id)
        assert rebound_session is not None
        self.assertEqual(rebound_session.endpoint, game_endpoint)

    def test_two_consoles_behind_one_nat_keep_their_own_sessions(self) -> None:
        # Public ports of two AM Beta1 consoles in a live capture (2026-12-23): the
        # NAT reuses a port already in game for the other console's bootstrap
        # login, as that goes to another server port.
        create_accounts(self._config, 'second')
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        game = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin(), role='game')
        port_2000 = Endpoint(host='198.51.100.7', port=2000)
        port_1024 = Endpoint(host='198.51.100.7', port=1024)

        def login(username: str, bootstrap_endpoint: Endpoint, game_endpoint: Endpoint) -> None:
            request = _login_request(bootstrap_endpoint, login_client_payload(username.encode()))
            self.assertTrue(bootstrap.handle_datagram(_encode(request), bootstrap_endpoint).messages)
            enter_game(username, game_endpoint)

        def enter_game(username: str, endpoint: Endpoint) -> None:
            kics = replace(_login_request(endpoint, kics_login_payload(username)),
                           command=commands.CMD_LOGIN_TO_KICS, session_id=0x026407D0)
            self.assertTrue(game.handle_datagram(_encode(kics), endpoint).messages)

        def players() -> dict[int, str]:
            return {session.endpoint.port: session.username for session in game._sessions.all()}

        login('test', port_2000, port_2000)
        login('second', port_2000, port_1024)
        self.assertEqual(players(), {2000: 'test', 1024: 'second'})

        # The first console logs in again, its bootstrap login on the second's port.
        login('test', port_1024, port_2000)
        self.assertEqual(players(), {2000: 'test', 1024: 'second'})

        # Entering the game server again continues the console's own login.
        enter_game('second', port_1024)
        self.assertEqual(players(), {2000: 'test', 1024: 'second'})

    def test_login_needs_the_password_of_its_own_account(self) -> None:
        create_accounts(self._config, 'thief', password='other')
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        game = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin(), role='game')
        endpoint = Endpoint(host='203.0.113.9', port=2000)
        request = _login_request(endpoint, login_client_payload(b'test'))
        self.assertTrue(bootstrap.handle_datagram(_encode(request), endpoint).messages)

        # The answer to another account's challenge does not pass this login.
        answer = _build_valid_bootstrap_check_payload(self._config.server.bootstrap_key, login_proof('thief', 'other'))
        check = replace(request, command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK, payload=answer)
        self.assertEqual([message.command for message in bootstrap.handle_datagram(_encode(check), endpoint).messages],
                         [commands.CMD_BOOTSTRAP_LOGIN_FAIL])

        # Nor does going straight to the game server with that proof or none.
        forged = bytearray(kics_login_payload('test'))
        forged[0x28:0x48] = login_proof('thief', 'other')
        for payload in (bytes(forged), bytes(forged[:0x24]) + bytes(0x10C)):
            kics = replace(request, command=commands.CMD_LOGIN_TO_KICS, payload=payload)
            self.assertFalse(game.handle_datagram(_encode(kics), endpoint).messages)
        self.assertFalse(game._sessions.all())

        kics = replace(request, command=commands.CMD_LOGIN_TO_KICS, payload=kics_login_payload('test'))
        self.assertTrue(game.handle_datagram(_encode(kics), endpoint).messages)

    def test_ending_an_old_session_keeps_the_login_that_replaces_it(self) -> None:
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        game = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin(), role='game')
        endpoint = Endpoint(host='198.51.100.7', port=2000)
        request = _login_request(endpoint, login_client_payload(b'test'))
        kics = replace(request, command=commands.CMD_LOGIN_TO_KICS, payload=kics_login_payload('test'))
        bootstrap.handle_datagram(_encode(request), endpoint)
        session_id = game.handle_datagram(_encode(kics), endpoint).messages[0].session_id

        # The console crashed; its old session times out during the new login.
        bootstrap.handle_datagram(_encode(request), endpoint)
        game.handle_transport_timeout(endpoint, session_id)

        self.assertTrue(game.handle_datagram(_encode(kics), endpoint).messages)

    def test_bootstrap_transport_timeout_keeps_handoff_for_repeated_kics(self) -> None:
        # SWAN clients leave bootstrap's reliable 0x2d unacknowledged when they
        # switch target port to the game server; timing out the bootstrap
        # session 60 s later must not delete the shared handoff needed for
        # repeated KICS logins (such as Monster Hunter Land switching).
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        game = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin(), role='game')
        endpoint = Endpoint(host='198.51.100.8', port=2000)

        request = _login_request(endpoint, login_client_payload(b'test'))
        challenge = bootstrap.handle_datagram(_encode(request), endpoint)
        self.assertTrue(challenge.messages)
        session_id = challenge.messages[0].session_id

        answer = _build_valid_bootstrap_check_payload(self._config.server.bootstrap_key, login_proof('test'))
        check = replace(
            request,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=1,
            payload=answer,
        )
        success = bootstrap.handle_datagram(_encode(check), endpoint)
        self.assertEqual([m.command for m in success.messages], [commands.CMD_BOOTSTRAP_LOGIN_SUCCESS])

        kics = replace(request, command=commands.CMD_LOGIN_TO_KICS, payload=kics_login_payload('test'))
        self.assertTrue(game.handle_datagram(_encode(kics), endpoint).messages)

        # Bootstrap times out its unacked 0x2d after 60 s.
        bootstrap.handle_transport_timeout(endpoint, session_id)
        self.assertIsNone(bootstrap._sessions.get(session_id))  # noqa: SLF001

        # Repeated KICS on the game server still finds the valid handoff.
        self.assertTrue(game.handle_datagram(_encode(kics), endpoint).messages)

    def test_bootstrap_reused_nat_port_restarts_superseded_session_reliables(self) -> None:
        create_accounts(self._config, 'second')
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        endpoint = Endpoint(host='198.51.100.9', port=2000)

        first = bootstrap.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'test'))), endpoint)
        first_session_id = first.messages[0].session_id

        second = bootstrap.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'second'))), endpoint)
        second_session_id = second.messages[0].session_id
        self.assertNotEqual(first_session_id, second_session_id)
        self.assertIn((endpoint, first_session_id), second.reliable_restarts)

        # Timing out the superseded session id must not end the new session on the same endpoint.
        bootstrap.handle_transport_timeout(endpoint, first_session_id)
        self.assertIsNotNone(bootstrap._sessions.get(second_session_id))  # noqa: SLF001

        # Re-logging in as the same account from a new port also restarts its reliables
        # (and repeating from the same port does not duplicate reliable_restarts).
        new_port = Endpoint(host='198.51.100.9', port=1024)
        moved = bootstrap.handle_datagram(_encode(_login_request(new_port, login_client_payload(b'second'))), new_port)
        self.assertEqual(moved.reliable_restarts, [(new_port, second_session_id)])
        same_port = bootstrap.handle_datagram(_encode(_login_request(new_port, login_client_payload(b'second'))), new_port)
        self.assertEqual(same_port.reliable_restarts, [(new_port, second_session_id)])

    def test_game_kics_superseding_and_failure_reliable_restarts(self) -> None:
        create_accounts(self._config, 'second')
        bootstrap = SnapProtocolEngine(config=self._config, role='bootstrap')
        game = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin(), role='game')
        endpoint = Endpoint(host='198.51.100.10', port=2000)

        bootstrap.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'test'))), endpoint)
        kics_first = replace(_login_request(endpoint, kics_login_payload('test')), command=commands.CMD_LOGIN_TO_KICS)
        first = game.handle_datagram(_encode(kics_first), endpoint)
        first_sid = first.messages[0].session_id
        self.assertEqual(first.reliable_restarts, [(endpoint, first_sid)])

        # Fresh bootstrap handoff for the same account on the same endpoint: single entry, no duplicate.
        bootstrap.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'test'))), endpoint)
        relogin = game.handle_datagram(_encode(kics_first), endpoint)
        self.assertEqual(relogin.reliable_restarts, [(endpoint, first_sid)])

        # Rejected KICS login (bad proof) on an occupied endpoint must not drop existing reliables.
        bad = bytearray(kics_login_payload('second'))
        bad[0x28:0x48] = b'\x00' * 32
        rejected = game.handle_datagram(
            _encode(replace(_login_request(endpoint, bytes(bad)), command=commands.CMD_LOGIN_TO_KICS)),
            endpoint,
        )
        self.assertEqual(rejected.messages, [])
        self.assertEqual(rejected.reliable_restarts, [])

        # Legitimate KICS for another account superseding the endpoint restarts both old and new sessions.
        bootstrap.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'second'))), endpoint)
        kics_second = replace(_login_request(endpoint, kics_login_payload('second')), command=commands.CMD_LOGIN_TO_KICS)
        second = game.handle_datagram(_encode(kics_second), endpoint)
        second_sid = second.messages[0].session_id
        self.assertEqual(second.reliable_restarts, [(endpoint, first_sid), (endpoint, second_sid)])

    def test_bootstrap_role_rejects_game_only_login_to_kics_handler(self) -> None:
        engine = SnapProtocolEngine(config=self._config, role='bootstrap')
        endpoint = Endpoint(host='127.0.0.1', port=50012)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS,
            session_id=0x11223344,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'',
        )

        result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.messages)
        self.assertEqual(len(result.errors), 1)
        self.assertIn('Unhandled command 0x01', result.errors[0])

    def test_game_role_rejects_bootstrap_only_login_client_handler(self) -> None:
        engine = SnapProtocolEngine(
            config=self._config,
            plugin=AutoModellistaPlugin(),
            role='game',
        )
        endpoint = Endpoint(host='127.0.0.1', port=50013)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )

        result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.messages)
        self.assertEqual(len(result.errors), 1)
        self.assertIn('Unhandled command 0x2c', result.errors[0])

    def test_bootstrap_success_payload_uses_explicit_game_target_mapping(self) -> None:
        config = replace(
            self._config,
            server=replace(
                self._config.server,
                game_targets=(
                    GameServerTargetConfig(
                        game_identifier='monsterhunter',
                        host='203.0.113.90',
                        port=10090,
                    ),
                ),
            ),
        )
        engine = SnapProtocolEngine(config=config, role='bootstrap')
        endpoint = Endpoint(host='127.0.0.1', port=50014)

        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test', MONSTER_HUNTER_NA_TITLE_CODE),
        )
        login_result = engine.handle_datagram(_encode(login_request), endpoint)
        self.assertFalse(login_result.errors)
        session_id = login_result.messages[0].session_id

        check_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=1,
            acknowledge_number=0,
            payload=_build_valid_bootstrap_check_payload(
                config.server.bootstrap_key,
                login_proof('test'),
            ),
        )
        check_result = engine.handle_datagram(_encode(check_request), endpoint)

        self.assertFalse(check_result.errors)
        clear = _decrypt_blowfish(config.server.bootstrap_key, check_result.messages[0].payload)
        self.assertEqual(get_u32(clear, 40), 0xCB00715A)
        self.assertEqual(get_u32(clear, 44), 10090)
        self.assertEqual(get_u32(clear, 48), 10090)

    def test_bootstrap_login_fails_when_identified_game_has_no_target(self) -> None:
        config = replace(
            self._config,
            server=replace(
                self._config.server,
                game_targets=(
                    GameServerTargetConfig(
                        game_identifier=self._config.server.game_plugin,
                        host=self._config.server.game.advertise_host or self._config.server.game.host,
                        port=self._config.server.game.port,
                    ),
                ),
            ),
        )
        engine = SnapProtocolEngine(config=config, role='bootstrap')
        endpoint = Endpoint(host='127.0.0.1', port=50015)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test', MONSTER_HUNTER_NA_TITLE_CODE),
        )

        result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_FAIL)


    def test_bootstrap_drops_logins_from_unknown_titles(self) -> None:
        engine = SnapProtocolEngine(config=self._config, role='bootstrap')
        endpoint = Endpoint(host='127.0.0.1', port=50016)
        request = _login_request(endpoint, login_client_payload(b'test', 0x1234))

        with self.assertLogs('opensnap.core.bootstrap', 'WARNING') as captured:
            result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.errors)
        self.assertFalse(result.messages)
        self.assertIn('SN@P title 0x1234 (footer 0xba476611) is unknown or not served here', '\n'.join(captured.output))

    def test_bootstrap_games_drop_logins_from_other_games(self) -> None:
        config = replace(self._config, server=replace(self._config.server, bootstrap_games=('monsterhunter',)))
        engine = SnapProtocolEngine(config=config, role='bootstrap')
        endpoint = Endpoint(host='127.0.0.1', port=50017)

        with self.assertLogs('opensnap.core.bootstrap', 'WARNING') as captured:
            result = engine.handle_datagram(_encode(_login_request(endpoint, login_client_payload(b'test'))), endpoint)

        self.assertFalse(result.messages)
        self.assertIn('SN@P title 0xcaad (footer 0xba476611) is unknown or not served here', '\n'.join(captured.output))


def _login_request(endpoint: Endpoint, payload: bytes) -> SnapMessage:
    return SnapMessage(
        endpoint=endpoint,
        type_flags=FLAG_CHANNEL_BITS,
        packet_number=0,
        command=commands.CMD_LOGIN_CLIENT,
        session_id=0,
        sequence_number=0,
        acknowledge_number=0,
        payload=payload,
    )


def _encode(message: SnapMessage) -> bytes:
    """Encode one request message for the engine."""

    return encode_messages([message])


def _build_valid_bootstrap_check_payload(bootstrap_key: bytes, proof: bytes) -> bytes:
    """Build the minimal bootstrap-check payload accepted by auth."""

    plaintext = bytearray(136)
    plaintext[8:8 + len(proof)] = proof
    return _encrypt_blowfish_ecb(bootstrap_key, bytes(plaintext))


def _decrypt_blowfish(bootstrap_key: bytes, payload: bytes) -> bytes:
    """Decrypt a bootstrap payload for assertions."""

    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.decrepit.ciphers import algorithms as decrepit_algorithms
    from cryptography.hazmat.primitives.ciphers import Cipher, modes

    cipher = Cipher(decrepit_algorithms.Blowfish(bootstrap_key), modes.ECB(), backend=default_backend())
    decryptor = cipher.decryptor()
    return decryptor.update(payload) + decryptor.finalize()


if __name__ == '__main__':
    unittest.main()
