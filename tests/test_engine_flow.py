"""Engine integration tests."""

from dataclasses import replace
import struct
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.decrepit.ciphers import algorithms as decrepit_algorithms
from cryptography.hazmat.primitives.ciphers import Cipher, modes

from opensnap.config import GameServerTargetConfig, StorageConfig, default_app_config
from opensnap.core.engine import SnapProtocolEngine
from opensnap.core.sessions import ReliableReceipt
from opensnap.plugins.automodellista import AutoModellistaPlugin
from opensnap.plugins.automodellista_beta1 import AutoModellistaBeta1Plugin
from opensnap.protocol import commands
from opensnap.protocol.codec import decode_datagram
from opensnap.protocol.constants import (
    BOOTSTRAP_LOGIN_FAIL_REASON_INVALID_PASSWORD,
    FLAG_CHANNEL_BITS,
    FLAG_ROOM,
    FLAG_LOBBY,
    FLAG_MULTI,
    FLAG_RELAY,
    FLAG_RELIABLE,
    FLAG_RESPONSE,
    FOOTER_BYTES_KAGE,
    RESULT_ERROR_CODE_GENERIC,
)
from opensnap.protocol.fields import get_c_string, get_u32
from opensnap.protocol.models import Endpoint, SnapMessage
from tests.support import (
    RecordingDispatcher,
    create_accounts,
    kics_login_payload,
    login_client_payload,
    login_proof,
    serving,
)


class EngineFlowTests(unittest.TestCase):
    """Smoke tests for main login and lobby flow."""

    def setUp(self) -> None:
        self._temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_directory.cleanup)
        self._config = replace(
            serving(default_app_config(), 'automodellista'),
            storage=StorageConfig(
                backend='sqlite',
                sqlite_path=f'{self._temp_directory.name}/engine-flow.sqlite',
            ),
        )
        create_accounts(self._config, 'test', 'test2')

    def test_login_and_kics_flow(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50000)

        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )
        login_result = engine.handle_datagram(_encode(login_request), endpoint)
        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        self.assertEqual(login_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_SWAN)

        session_id = login_result.messages[0].session_id
        check_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=1,
            acknowledge_number=0,
            payload=_build_valid_bootstrap_check_payload(config.server.bootstrap_key, login_proof('test')),
        )
        check_result = engine.handle_datagram(_encode(check_request), endpoint)
        self.assertFalse(check_result.errors)
        self.assertEqual(len(check_result.messages), 1)
        self.assertEqual(check_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_SUCCESS)
        success_clear = _decrypt_blowfish(config.server.bootstrap_key, check_result.messages[0].payload)
        self.assertEqual(get_c_string(success_clear, 0), 'test')
        self.assertNotEqual(get_u32(success_clear, 40), 0)
        self.assertEqual(get_u32(success_clear, 44), config.server.game.port)
        self.assertEqual(get_u32(success_clear, 48), config.server.game.port)
        self.assertEqual(get_u32(success_clear, 52), 32)
        self.assertEqual(get_u32(success_clear, 56), 0)
        self.assertEqual(success_clear[60:92], login_proof('test'))

        team_payload = bytearray(kics_login_payload('test'))
        team_payload[0x128:0x12F] = b'team-a\x00'
        kics_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS,
            session_id=session_id,
            sequence_number=2,
            acknowledge_number=0,
            payload=bytes(team_payload),
        )
        kics_result = engine.handle_datagram(_encode(kics_request), endpoint)
        self.assertFalse(kics_result.errors)
        self.assertEqual(len(kics_result.messages), 1)
        self.assertEqual(kics_result.messages[0].command, 0x29)
        self.assertEqual(get_u32(kics_result.messages[0].payload, 8), session_id)

    def test_kics_result_follows_bootstrap_unreliable_sequence_after_reliable_check(self) -> None:
        """AM release sends the login check reliably (0x41, `b0 98`) and drops an
        unreliable packet numbered below the last one it accepted plus one
        (`0x002f5028`), which the KICS login does not reset; the KICS result
        must follow the bootstrap's unreliable 0x40, not its reliable 0x2d."""

        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50004)

        swan = engine.handle_datagram(_encode(SnapMessage(
            endpoint=endpoint, type_flags=FLAG_CHANNEL_BITS, packet_number=0,
            command=commands.CMD_LOGIN_CLIENT, session_id=0, sequence_number=0,
            acknowledge_number=0, payload=login_client_payload(b'test'),
        )), endpoint).messages[0]
        self.assertFalse(swan.type_flags & FLAG_RELIABLE)
        session_id = swan.session_id

        success = engine.handle_datagram(_encode(SnapMessage(
            endpoint=endpoint, type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE, packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK, session_id=session_id, sequence_number=0,
            acknowledge_number=0,
            payload=_build_valid_bootstrap_check_payload(config.server.bootstrap_key, login_proof('test')),
        )), endpoint).messages[0]
        self.assertEqual(success.command, commands.CMD_BOOTSTRAP_LOGIN_SUCCESS)
        handoff = engine._storage.handoffs.get(session_id)  # noqa: SLF001
        self.assertEqual(handoff.sequence_number, swan.sequence_number)

        team_payload = bytearray(kics_login_payload('test'))
        team_payload[0x128:0x12F] = b'team-a\x00'
        kics = engine.handle_datagram(_encode(SnapMessage(
            endpoint=endpoint, type_flags=FLAG_CHANNEL_BITS, packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS, session_id=session_id, sequence_number=1,
            acknowledge_number=0, payload=bytes(team_payload),
        )), endpoint).messages
        result = [m for m in kics if m.command == 0x29][0]
        self.assertFalse(result.type_flags & FLAG_RELIABLE)
        self.assertGreater(result.sequence_number, swan.sequence_number)

    def test_login_and_kics_flow_tolerates_zero_sequence_reuse(self) -> None:
        """Keep the observed bootstrap/login sequence-0 reuse behavior."""

        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50002)

        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )
        login_result = engine.handle_datagram(_encode(login_request), endpoint)
        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        self.assertEqual(login_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_SWAN)

        session_id = login_result.messages[0].session_id
        check_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=_build_valid_bootstrap_check_payload(config.server.bootstrap_key, login_proof('test')),
        )
        check_result = engine.handle_datagram(_encode(check_request), endpoint)
        self.assertFalse(check_result.errors)
        self.assertEqual(len(check_result.messages), 1)
        self.assertEqual(check_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_SUCCESS)
        success_clear = _decrypt_blowfish(config.server.bootstrap_key, check_result.messages[0].payload)
        self.assertEqual(get_c_string(success_clear, 0), 'test')

        team_payload = bytearray(kics_login_payload('test'))
        team_payload[0x128:0x12F] = b'team-a\x00'
        kics_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=bytes(team_payload),
        )
        kics_result = engine.handle_datagram(_encode(kics_request), endpoint)
        self.assertFalse(kics_result.errors)
        self.assertEqual(len(kics_result.messages), 1)
        self.assertEqual(kics_result.messages[0].command, commands.CMD_RESULT_LOGIN_TO_KICS)
        self.assertEqual(get_u32(kics_result.messages[0].payload, 8), session_id)

    def test_bootstrap_check_rejects_wrapped_shape_without_login_proof(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50003)

        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )
        login_result = engine.handle_datagram(_encode(login_request), endpoint)
        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        session_id = login_result.messages[0].session_id

        wrapped_shape = struct.pack('>2L', 0x80, 0) + (bytes(range(32)) + (b'ABCDEFGH' * 12))
        check_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            session_id=session_id,
            sequence_number=1,
            acknowledge_number=0,
            payload=_encrypt_blowfish(config.server.bootstrap_key, wrapped_shape),
        )
        check_result = engine.handle_datagram(_encode(check_request), endpoint)

        self.assertFalse(check_result.errors)
        self.assertEqual(len(check_result.messages), 1)
        self.assertEqual(check_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_FAIL)
        self.assertEqual(get_u32(check_result.messages[0].payload, 0), 0)
        self.assertEqual(get_u32(check_result.messages[0].payload, 4), BOOTSTRAP_LOGIN_FAIL_REASON_INVALID_PASSWORD)

    def test_login_client_with_kage_footer_uses_kage_bootstrap_variant(self) -> None:
        engine_accounts = self._kage_engine_accounts()
        account = engine_accounts.get_by_name('test')
        assert account is not None
        engine_accounts.set_kage_login_key(account, b'1111')
        config = replace(
            self._config,
            server=replace(
                self._config.server,
                game_targets=self._config.server.game_targets + (
                    GameServerTargetConfig(
                        game_identifier='automodellista_beta1',
                        host='127.0.0.1',
                        port=self._config.server.game.port,
                    ),
                ),
            ),
        )
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        self.addCleanup(engine.close)
        endpoint = Endpoint(host='127.0.0.1', port=50014)

        raw_login = b'test'
        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(raw_login),
        )

        with patch(
            'opensnap.core.bootstrap.handlers._resolve_local_host_for_client',
            return_value='127.0.0.1',
        ):
            from opensnap.protocol.codec import encode_messages

            login_result = engine.handle_datagram(
                encode_messages([login_request], footer_bytes=FOOTER_BYTES_KAGE),
                endpoint,
            )

        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        challenge = login_result.messages[0]
        self.assertEqual(challenge.command, commands.CMD_BOOTSTRAP_LOGIN_SUCCESS)
        self.assertTrue(challenge.type_flags & FLAG_RESPONSE)

        # The client decrypts with the password typed in game, not the login.
        clear = _decrypt_blowfish(b'1111', challenge.payload)
        self.assertEqual(get_c_string(clear, 0), raw_login.decode('utf-8'))
        self.assertNotEqual(get_u32(clear, 40), 0)
        self.assertEqual(get_u32(clear, 44), config.server.game.port)
        self.assertEqual(get_u32(clear, 48), config.server.game.port)
        self.assertEqual(get_u32(clear, 52), 32)
        self.assertEqual(get_u32(clear, 56), 0)
        self.assertEqual(clear[60:92], account.login_proof)

    def test_login_client_with_kage_footer_without_kage_login_key_is_refused(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        self.addCleanup(engine.close)
        endpoint = Endpoint(host='127.0.0.1', port=50016)
        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )
        from opensnap.protocol.codec import encode_messages

        result = engine.handle_datagram(encode_messages([login_request], footer_bytes=FOOTER_BYTES_KAGE), endpoint)

        self.assertFalse(result.errors)
        self.assertEqual([message.command for message in result.messages], [commands.CMD_BOOTSTRAP_LOGIN_FAIL])
        self.assertIsNone(engine._sessions.get_by_endpoint(endpoint))

    def _kage_engine_accounts(self):
        from opensnap.storage.factory import create_storage

        storage = create_storage(self._config)
        self.addCleanup(storage.close)
        return storage.accounts

    def test_login_client_with_primary_footer_and_single_string_uses_primary_bootstrap_variant(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50015)

        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'test'),
        )

        login_result = engine.handle_datagram(_encode(login_request), endpoint)

        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        challenge = login_result.messages[0]
        self.assertEqual(challenge.command, commands.CMD_BOOTSTRAP_LOGIN_SWAN)

        clear = _decrypt_blowfish(config.server.bootstrap_key, challenge.payload)
        account = engine._accounts.get_by_name('test')
        assert account is not None
        zero, port, seed_length = struct.unpack_from('>HHL', clear, 0)
        self.assertEqual(zero, 0)
        self.assertEqual(port, config.server.bootstrap.port)
        self.assertEqual(seed_length, len(account.seed.encode('utf-8')))

    def test_send_echo_returns_same_command_and_echoed_payload(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50016)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_SEND_ECHO,
            session_id=0x12345678,
            sequence_number=9,
            acknowledge_number=0,
            payload=struct.pack('>I', 0xDEADBEEF) + b'extra',
        )

        result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        response = result.messages[0]
        self.assertEqual(response.command, commands.CMD_SEND_ECHO)
        self.assertEqual(response.type_flags, FLAG_CHANNEL_BITS | FLAG_RESPONSE)
        self.assertEqual(response.acknowledge_number, request.sequence_number)
        self.assertEqual(response.payload, struct.pack('>I', 0xDEADBEEF) + b'extra')

    def test_send_echo_reliable_room_request_keeps_full_payload(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50017)
        payload = bytes([0x01]) * 64
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_ECHO,
            session_id=0x12345678,
            sequence_number=4,
            acknowledge_number=0,
            payload=payload,
        )

        result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        response = result.messages[0]
        self.assertEqual(response.command, commands.CMD_SEND_ECHO)
        # The answer to a reliable request is reliable.
        self.assertEqual(response.type_flags, FLAG_ROOM | FLAG_RESPONSE | FLAG_RELIABLE)
        self.assertEqual(response.acknowledge_number, request.sequence_number)
        self.assertEqual(response.payload, payload)

    def test_login_client_unknown_account_logs_warning(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50006)
        login_request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_CLIENT,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=login_client_payload(b'no-such-user\n'),
        )

        with self.assertLogs('opensnap.core.bootstrap', level='WARNING') as captured:
            login_result = engine.handle_datagram(_encode(login_request), endpoint)

        self.assertFalse(login_result.errors)
        self.assertEqual(len(login_result.messages), 1)
        self.assertEqual(login_result.messages[0].command, commands.CMD_BOOTSTRAP_LOGIN_FAIL)
        self.assertIn('account', '\n'.join(captured.output))

    def test_unhandled_command_reports_diagnostic_error(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50005)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=0x99,
            session_id=0x12345678,
            sequence_number=7,
            acknowledge_number=3,
            payload=b'\x12\x34',
        )

        with self.assertLogs('opensnap.engine', level='WARNING') as captured:
            result = engine.handle_datagram(_encode(request), endpoint)

        self.assertEqual(result.messages, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn('Unhandled command 0x99', result.errors[0])
        self.assertIn('payload_len=2', result.errors[0])
        self.assertIn('payload_hex=12 34', result.errors[0])
        self.assertIn('Unhandled command 0x99', '\n'.join(captured.output))

    def test_join_without_session_logs_warning(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50007)
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=0xDEADBEEF,
            sequence_number=1,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )

        with self.assertLogs('opensnap.plugins.automodellista', level='WARNING') as captured:
            result = engine.handle_datagram(_encode(request), endpoint)

        self.assertEqual(result.messages, [])
        self.assertFalse(result.errors)
        self.assertIn('no session matched', '\n'.join(captured.output))

    def test_send_target_short_payload_logs_warning_and_acks(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50008)
        session_id = _create_session_via_login(engine, endpoint, 'test')

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=session_id,
            sequence_number=4,
            acknowledge_number=0,
            payload=b'\x81\x03',
        )

        with self.assertLogs('opensnap.plugins.automodellista', level='WARNING') as captured:
            result = engine.handle_datagram(_encode(request), endpoint)

        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(result.messages[0].sequence_number, 0)
        self.assertEqual(result.messages[0].packet_number, 0)
        self.assertEqual(result.messages[0].acknowledge_number, 4)
        self.assertIn('short send-target payload', '\n'.join(captured.output))

    def test_lobby_query_returns_all_configured_lobbies(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50001)

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_QUERY_LOBBIES,
            session_id=0,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'',
        )
        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)

        payload = result.messages[0].payload
        lobby_count = struct.unpack_from('>L', payload, 8)[0]
        self.assertEqual(lobby_count, len(config.lobbies))

    def test_join_lobby_rejects_lobby_id_above_configured_max(self) -> None:
        config = replace(
            self._config,
            server=replace(self._config.server, max_lobbies=1),
        )
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50009)
        session_id = _create_session_via_login(engine, endpoint, 'test')

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=session_id,
            sequence_number=1,
            acknowledge_number=0,
            payload=struct.pack('>L', 2),
        )
        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0].command, commands.CMD_RESULT_ERROR)
        self.assertEqual(
            struct.unpack_from('>L', result.messages[0].payload, 4)[0],
            RESULT_ERROR_CODE_GENERIC,
        )

        session = engine._sessions.get(session_id)  # noqa: SLF001
        assert session is not None
        self.assertEqual(session.lobby_id, 0)

    def test_multi_query_attribute_returns_one_serialized_multi_response(self) -> None:
        config = replace(
            self._config,
            server=replace(self._config.server, max_lobbies=2),
        )
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50003)
        session_id = _create_session_via_login(engine, endpoint, 'test')

        first = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_QUERY_ATTRIBUTE,
            session_id=session_id,
            sequence_number=2,
            acknowledge_number=0,
            payload=struct.pack('>L4s', 1, b'USER'),
            size_word_override=(FLAG_CHANNEL_BITS | FLAG_MULTI | FLAG_RELIABLE) | 0x0018,
        )
        second = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=1,
            command=commands.CMD_QUERY_ATTRIBUTE,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=struct.pack('>L4s', 2, b'USER'),
        )
        burst = _encode_many([first, second])

        result = engine.handle_datagram(burst, endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)

        encoded = engine.encode_messages(result.messages)
        self.assertLessEqual(len(encoded), 892)
        decoded = decode_datagram(encoded, endpoint)
        self.assertEqual(len(decoded), 2)

        # The reliable outer and its entries form one window unit: the client
        # takes only the leading run of `0x8000` entries into the window
        # (`CountRUDPMessageSize` `0x2f490c`) and drops trailing unreliable ones.
        self.assertEqual(decoded[0].command, commands.CMD_QUERY_ATTRIBUTE)
        self.assertEqual(decoded[0].type_flags, FLAG_CHANNEL_BITS | FLAG_RESPONSE | FLAG_MULTI | FLAG_RELIABLE)
        self.assertEqual(decoded[0].acknowledge_number, 2)
        self.assertEqual(decoded[0].payload, struct.pack('>L4sL', 1, b'USER', 0))

        self.assertEqual(encoded[28:30], b'\xd0\x1c')
        self.assertEqual(decoded[1].command, commands.CMD_QUERY_ATTRIBUTE)
        self.assertEqual(decoded[1].type_flags, FLAG_LOBBY | FLAG_RESPONSE | FLAG_RELIABLE)
        self.assertEqual(decoded[1].sequence_number, 0)
        self.assertEqual(decoded[1].acknowledge_number, 2)
        self.assertEqual(decoded[1].payload, struct.pack('>L4sL', 2, b'USER', 0))

    def test_room_query_attribute_returns_room_member_count_in_low_halfword_of_u32(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50004)
        endpoint_two = Endpoint(host='127.0.0.2', port=50005)

        session_one = _create_session_via_login(engine, endpoint_one, 'test')
        session_two = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, session_one, lobby_id=1, sequence=1)
        _join_lobby(engine, endpoint_two, session_two, lobby_id=1, sequence=1)
        room_id = _create_room(engine, endpoint_one, session_one, sequence=2, room_name='room-user-count')
        _join_room(engine, endpoint_two, session_two, room_id=room_id, sequence=2)

        request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_QUERY_ATTRIBUTE,
            session_id=session_two,
            sequence_number=3,
            acknowledge_number=0,
            payload=struct.pack('>L4s', room_id, b'USER'),
        )

        result = engine.handle_datagram(_encode(request), endpoint_two)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0].command, commands.CMD_QUERY_ATTRIBUTE)
        self.assertEqual(result.messages[0].acknowledge_number, 3)
        self.assertEqual(result.messages[0].payload, struct.pack('>L4sL', room_id, b'USER', 2))
        self.assertEqual(struct.unpack_from('>H', result.messages[0].payload, 10)[0], 2)

    def test_multi_followup_logs_embedded_ack_marker(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50004)
        session_id = _create_session_via_login(engine, endpoint, 'test')

        first = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_QUERY_ATTRIBUTE,
            session_id=session_id,
            sequence_number=2,
            acknowledge_number=123,
            payload=struct.pack('>L4s', 1, b'USER'),
            size_word_override=(FLAG_CHANNEL_BITS | FLAG_MULTI | FLAG_RELIABLE) | 0x0018,
        )
        second = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=1,
            command=commands.CMD_QUERY_ATTRIBUTE,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=struct.pack('>L4s', 2, b'USER'),
        )

        with self.assertLogs('opensnap.engine', level='DEBUG') as captured:
            engine.handle_datagram(_encode_many([first, second]), endpoint)

        joined = '\n'.join(captured.output)
        self.assertIn('seq=2 ack=123 payload=8', joined)
        self.assertIn('seq=0 ack=<embedded> payload=8', joined)

    def test_lobby_chat_accepts_simplified_lobby_relay_type_word(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50010)
        endpoint_two = Endpoint(host='127.0.0.2', port=50011)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')

        _join_lobby(engine, endpoint_one, sender_session, lobby_id=20, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=20, sequence=3)

        chat_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_RELAY | FLAG_LOBBY,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=b'\x04\x04testteamhello',
        )
        chat_result = engine.handle_datagram(_encode(chat_request), endpoint_one)
        self.assertFalse(chat_result.errors)

        self.assertEqual(len(chat_result.messages), 2)
        ack_messages = [message for message in chat_result.messages if message.command == commands.CMD_ACK]
        chat_messages = [message for message in chat_result.messages if message.command == commands.CMD_SEND]
        self.assertEqual(len(ack_messages), 1)
        self.assertEqual(len(chat_messages), 1)

        self.assertEqual(ack_messages[0].session_id, sender_session)
        self.assertEqual(ack_messages[0].endpoint, endpoint_one)
        self.assertEqual(ack_messages[0].type_flags, FLAG_CHANNEL_BITS | FLAG_RESPONSE)

        chat_session_ids = {message.session_id for message in chat_messages}
        self.assertEqual(chat_session_ids, {receiver_session})
        chat_endpoints = {message.endpoint for message in chat_messages}
        self.assertEqual(chat_endpoints, {endpoint_two})
        self.assertEqual(chat_messages[0].payload, chat_request.payload)

    def test_lobby_chat_accepts_raw_release_lobby_relay_type_word(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50012)
        endpoint_two = Endpoint(host='127.0.0.2', port=50013)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')

        _join_lobby(engine, endpoint_one, sender_session, lobby_id=20, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=20, sequence=3)

        chat_request = SnapMessage(
            endpoint=endpoint_one,
            # `SLUS_206.42` `cpnSendChatText` sends Club Meeting chat through
            # `kkSendTextChat(..., a3=0x1000)`, producing the raw lobby relay
            # type word `0xb400` rather than the simplified `0x1400` test shape.
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELAY | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=b'\x04\x04testteamhello',
        )
        chat_result = engine.handle_datagram(_encode(chat_request), endpoint_one)
        self.assertFalse(chat_result.errors)

        # One ACK to sender plus one chat callback per peer lobby member.
        self.assertEqual(len(chat_result.messages), 2)
        ack_messages = [message for message in chat_result.messages if message.command == commands.CMD_ACK]
        chat_messages = [message for message in chat_result.messages if message.command == commands.CMD_SEND]
        self.assertEqual(len(ack_messages), 1)
        self.assertEqual(len(chat_messages), 1)

        self.assertEqual(ack_messages[0].session_id, sender_session)
        self.assertEqual(ack_messages[0].endpoint, endpoint_one)
        self.assertEqual(ack_messages[0].type_flags, FLAG_CHANNEL_BITS | FLAG_RESPONSE)

        chat_session_ids = {message.session_id for message in chat_messages}
        self.assertEqual(chat_session_ids, {receiver_session})
        chat_endpoints = {message.endpoint for message in chat_messages}
        self.assertEqual(chat_endpoints, {endpoint_two})
        self.assertEqual(chat_messages[0].payload, chat_request.payload)

    def test_room_chat_broadcasts_to_other_room_members_and_acks_sender(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50020)
        endpoint_two = Endpoint(host='127.0.0.2', port=50021)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-chat')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        chat_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_RELAY | FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x04\x04testteamhello-room',
        )
        chat_result = engine.handle_datagram(_encode(chat_request), endpoint_one)
        self.assertFalse(chat_result.errors)

        self.assertEqual(len(chat_result.messages), 2)
        ack_messages = [message for message in chat_result.messages if message.command == commands.CMD_ACK]
        chat_messages = [message for message in chat_result.messages if message.command == commands.CMD_SEND]
        self.assertEqual(len(ack_messages), 1)
        self.assertEqual(len(chat_messages), 1)
        self.assertEqual(ack_messages[0].endpoint, endpoint_one)

        chat_session_ids = {message.session_id for message in chat_messages}
        self.assertEqual(chat_session_ids, {receiver_session})
        chat_endpoints = {message.endpoint for message in chat_messages}
        self.assertEqual(chat_endpoints, {endpoint_two})
        self.assertEqual(chat_messages[0].payload, chat_request.payload)

    def test_lobby_chat_skips_players_in_a_started_race(self) -> None:
        # Race loading reuses the memory of the client's chat log.
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        endpoints = [Endpoint(host=f'127.0.0.{index}', port=50030 + index) for index in range(1, 5)]
        sessions = [_create_session_via_login(engine, endpoint, 'test') for endpoint in endpoints]
        for endpoint, session_id in zip(endpoints, sessions):
            _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        def send(player: int, type_flags: int, command: int, payload: bytes, sequence: int) -> list[SnapMessage]:
            result = engine.handle_datagram(_encode(SnapMessage(
                endpoint=endpoints[player], type_flags=type_flags, packet_number=0, command=command,
                session_id=sessions[player], sequence_number=sequence, acknowledge_number=0, payload=payload,
            )), endpoints[player])
            self.assertFalse(result.errors)
            return result.messages

        def chat_reaches(sequence: int) -> list[int]:
            messages = send(3, FLAG_RELAY | FLAG_LOBBY | FLAG_ROOM, commands.CMD_SEND, b'\x04testhello', sequence)
            return [sessions.index(message.session_id) for message in messages if message.command == commands.CMD_SEND]

        room_id = _create_room(engine, endpoints[0], sessions[0], sequence=4, room_name='race')
        for player in (1, 2):
            _join_room(engine, endpoints[player], sessions[player], room_id=room_id, sequence=4)
        self.assertEqual(chat_reaches(4), [0, 1, 2])  # Waiting in the room.

        send(0, FLAG_ROOM, commands.CMD_SEND, b'\x80\x01', 5)
        self.assertEqual(chat_reaches(5), [])

        # One player leaving does not end the race for the others.
        send(2, FLAG_ROOM, commands.CMD_LEAVE, b'', 5)
        self.assertEqual(chat_reaches(6), [2])

        # Everyone back in the lobby, then a new room that has not started.
        for player in (1, 0):
            send(player, FLAG_ROOM, commands.CMD_LEAVE, b'', 6)
        _create_room(engine, endpoints[0], sessions[0], sequence=5, room_name='next')
        self.assertEqual(chat_reaches(7), [0, 1, 2])

    def test_room_join_notifies_existing_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50022)
        endpoint_two = Endpoint(host='127.0.0.2', port=50023)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        joiner_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, joiner_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='join-callback')
        join_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=joiner_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )
        join_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(join_result.errors)
        self.assertEqual(len(join_result.messages), 2)

        join_ack = join_result.messages[0]
        self.assertEqual(join_ack.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(join_ack.endpoint, endpoint_two)
        self.assertEqual(struct.unpack_from('>2L', join_ack.payload), (0x06, 0))

        callbacks = [message for message in join_result.messages[1:] if message.command == commands.CMD_JOIN]
        self.assertEqual(len(callbacks), 1)
        for callback in callbacks:
            self.assertEqual(callback.endpoint, endpoint_one)
            self.assertEqual(callback.session_id, host_session)
            self.assertEqual(callback.type_flags & FLAG_RESPONSE, FLAG_RESPONSE)
            # Reliable: the host's slots gain a joiner only from this callback.
            self.assertEqual(callback.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
            self.assertEqual(callback.acknowledge_number, 4)
            callback_username, callback_session_id, callback_unknown, callback_team = struct.unpack(
                '>16s2L16s',
                callback.payload,
            )
            self.assertEqual(callback_session_id, joiner_session)
            self.assertEqual(callback_unknown, 0)
            self.assertEqual(callback_username.rstrip(b'\x00').decode('utf-8'), 'test')
            self.assertEqual(callback_team.rstrip(b'\x00').decode('utf-8'), '')

    def test_lobby_join_result_wrapper_uses_operation_id(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50060)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=session_id,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )

        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        self.assertEqual(result.messages[0].command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(struct.unpack_from('>2L', result.messages[0].payload), (0x06, 0))

    def test_duplicate_reliable_room_join_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50110)
        endpoint_two = Endpoint(host='127.0.0.2', port=50111)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        joiner_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, joiner_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='dup-join-room')
        join_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=joiner_session,
            sequence_number=18,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )

        first_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        first_wrapper = first_result.messages[0]
        first_callback = first_result.messages[1]

        self.assertEqual(first_wrapper.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(first_callback.command, commands.CMD_JOIN)
        self.assertEqual(first_callback.endpoint, endpoint_one)
        self.assertEqual(first_callback.session_id, host_session)

        # The retry gets only a bare ACK: the result is reliable and resent by
        # the transport until ACKed, and the join is not run again.
        duplicate_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        ack = duplicate_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_two)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 18)

    def test_duplicate_reliable_room_join_after_intermediate_sync_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50120)
        endpoint_two = Endpoint(host='127.0.0.2', port=50121)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        joiner_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, joiner_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='join-retry-room')
        join_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=joiner_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )
        join_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(join_result.errors)
        self.assertEqual(len(join_result.messages), 2)

        sync_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_CHANGE_ATTRIBUTE,
            session_id=joiner_session,
            sequence_number=19,
            acknowledge_number=0,
            payload=struct.pack('>L', 0x77C00001),
        )
        sync_result = engine.handle_datagram(_encode(sync_request), endpoint_two)
        self.assertFalse(sync_result.errors)
        self.assertEqual(len(sync_result.messages), 1)

        stale_duplicate_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(stale_duplicate_result.errors)
        self.assertEqual(len(stale_duplicate_result.messages), 1)
        ack = stale_duplicate_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_two)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 4)

    def test_room_join_does_not_enqueue_background_retry_callbacks(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50122)
        endpoint_two = Endpoint(host='127.0.0.2', port=50123)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        joiner_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, joiner_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='join-no-tick-retry')
        join_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=joiner_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )
        join_result = engine.handle_datagram(_encode(join_request), endpoint_two)
        self.assertFalse(join_result.errors)
        self.assertEqual(len(join_result.messages), 2)
        self.assertEqual(engine.tick(), [])

    def test_beta1_room_callbacks_are_reliable_without_an_ack(self) -> None:
        # A Beta1 callback's ACK word would stop `kkSetRevAck` resending the
        # member's packets in flight (0x002ebaf4).
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaBeta1Plugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50122)
        endpoint_two = Endpoint(host='127.0.0.2', port=50123)
        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        joiner_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, joiner_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='beta1-join')
        join = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=joiner_session,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )
        joined = engine.handle_datagram(_encode(join), endpoint_two).messages
        leave = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=joiner_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )
        left = engine.handle_datagram(_encode(leave), endpoint_two).messages

        callbacks = [
            message for message in joined + left
            if message.command in (commands.CMD_JOIN, commands.CMD_LEAVE) and message.endpoint == endpoint_one
        ]
        self.assertEqual([(message.command, message.type_flags) for message in callbacks],
                         [(commands.CMD_JOIN, FLAG_ROOM | FLAG_RELIABLE), (commands.CMD_LEAVE, FLAG_ROOM | FLAG_RELIABLE)])

    def test_room_leave_notifies_remaining_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50112)
        endpoint_two = Endpoint(host='127.0.0.2', port=50113)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        leaver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, leaver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='leave-callback-room')
        _join_room(engine, endpoint_two, leaver_session, room_id=room_id, sequence=4)

        leave_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=leaver_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )
        leave_result = engine.handle_datagram(_encode(leave_request), endpoint_two)
        self.assertFalse(leave_result.errors)
        self.assertEqual(len(leave_result.messages), 2)
        # Numbered reliable packets are never dropped: the client's window
        # does not move on a room exit, so a dropped one is a permanent gap.
        self.assertEqual(leave_result.reliable_restarts, [])

        result_wrapper = leave_result.messages[0]
        callback = leave_result.messages[1]
        self.assertEqual(result_wrapper.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(result_wrapper.endpoint, endpoint_two)
        self.assertEqual(struct.unpack_from('>2L', result_wrapper.payload), (0x07, 0))

        self.assertEqual(callback.command, commands.CMD_LEAVE)
        self.assertEqual(callback.endpoint, endpoint_one)
        self.assertEqual(callback.session_id, host_session)
        self.assertEqual(callback.type_flags & FLAG_RESPONSE, FLAG_RESPONSE)
        self.assertEqual(callback.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(struct.unpack('>L', callback.payload)[0], leaver_session)

    def test_login_to_kics_reentry_clears_room_state_and_restarts_reliable_transport(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50124)

        host_session = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, host_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, endpoint, host_session, sequence=4, room_name='relogin-room-clear')

        team_payload = bytearray(kics_login_payload('test'))
        team_payload[0x128:0x12F] = b'team-a\x00'
        relogin = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LOGIN_TO_KICS,
            session_id=0x026407D0,
            sequence_number=5,
            acknowledge_number=0,
            payload=bytes(team_payload),
        )
        relogin_result = engine.handle_datagram(_encode(relogin), endpoint)

        self.assertFalse(relogin_result.errors)
        self.assertEqual(len(relogin_result.messages), 1)
        self.assertEqual(relogin_result.messages[0].command, commands.CMD_RESULT_LOGIN_TO_KICS)
        self.assertEqual(relogin_result.messages[0].session_id, host_session)
        # The client restarts its reliable numbering at the KICS login, so the
        # transport drops what it still holds under the old numbering.
        self.assertEqual(relogin_result.reliable_restarts, [(endpoint, host_session)])
        self.assertEqual(engine._sessions.get(host_session).room_id, 0)
        self.assertIsNone(engine._rooms.get(room_id))

    def test_host_room_leave_after_post_game_transition_keeps_normal_leave_flow(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50116)
        endpoint_two = Endpoint(host='127.0.0.2', port=50117)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        guest_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, guest_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='post-game-leave-room')
        _join_room(engine, endpoint_two, guest_session, room_id=room_id, sequence=4)

        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=host_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x8001),
                )
            ),
            endpoint_one,
        )

        guest_finish_payload = struct.pack('>H', 0x1469) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43'
        guest_finish_detail = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=guest_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=guest_finish_payload,
        )
        engine.handle_datagram(_encode(guest_finish_detail), endpoint_two)

        host_finish_payload = struct.pack('>H', 0x1468) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43'
        host_finish_detail = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=host_session,
            sequence_number=6,
            acknowledge_number=0,
            payload=host_finish_payload,
        )
        engine.handle_datagram(_encode(host_finish_detail), endpoint_one)

        guest_finish = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=guest_session,
            sequence_number=6,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0659) + b'\x00\x00\x26\x9a',
        )
        engine.handle_datagram(_encode(guest_finish), endpoint_two)

        host_finish = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=host_session,
            sequence_number=7,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
        )
        engine.handle_datagram(_encode(host_finish), endpoint_one)

        leave_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=host_session,
            sequence_number=8,
            acknowledge_number=0,
            payload=b'',
        )
        leave_result = engine.handle_datagram(_encode(leave_request), endpoint_one)
        self.assertFalse(leave_result.errors)
        self.assertEqual(len(leave_result.messages), 2)
        self.assertEqual(leave_result.reliable_restarts, [])

        result_wrapper = leave_result.messages[0]
        leave_callback = leave_result.messages[1]
        self.assertEqual(result_wrapper.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(struct.unpack_from('>2L', result_wrapper.payload), (0x07, 0))

        self.assertEqual(leave_callback.command, commands.CMD_LEAVE)
        self.assertEqual(leave_callback.endpoint, endpoint_two)
        self.assertEqual(struct.unpack('>L', leave_callback.payload)[0], host_session)
        self.assertEqual(leave_callback.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)

        # Post-game room leave still uses the normal leave selector.
        # Switching this wrapper to `0x06` routes the guest into the
        # join-game-room callback path ("Getting information").
        guest_leave_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=guest_session,
            sequence_number=7,
            acknowledge_number=0,
            payload=b'',
        )
        guest_leave_result = engine.handle_datagram(_encode(guest_leave_request), endpoint_two)
        self.assertFalse(guest_leave_result.errors)
        self.assertGreaterEqual(len(guest_leave_result.messages), 1)
        self.assertEqual(guest_leave_result.messages[0].command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(
            struct.unpack_from('>2L', guest_leave_result.messages[0].payload),
            (0x07, 0),
        )

    def test_guest_room_leave_after_post_game_transition_keeps_normal_leave_flow(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50118)
        endpoint_two = Endpoint(host='127.0.0.2', port=50119)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        guest_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, guest_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='post-game-guest-leave-room')
        _join_room(engine, endpoint_two, guest_session, room_id=room_id, sequence=4)

        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=host_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x8001),
                )
            ),
            endpoint_one,
        )

        guest_finish_payload = struct.pack('>H', 0x1469) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43'
        host_finish_payload = struct.pack('>H', 0x1468) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43'
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_two,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=guest_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=guest_finish_payload,
                )
            ),
            endpoint_two,
        )
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=host_session,
                    sequence_number=6,
                    acknowledge_number=0,
                    payload=host_finish_payload,
                )
            ),
            endpoint_one,
        )
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_two,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=guest_session,
                    sequence_number=6,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x0659) + b'\x00\x00\x26\x9a',
                )
            ),
            endpoint_two,
        )
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=host_session,
                    sequence_number=7,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
                )
            ),
            endpoint_one,
        )

        leave_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=guest_session,
            sequence_number=7,
            acknowledge_number=0,
            payload=b'',
        )
        leave_result = engine.handle_datagram(_encode(leave_request), endpoint_two)
        self.assertFalse(leave_result.errors)
        self.assertEqual(len(leave_result.messages), 2)

        result_wrapper = leave_result.messages[0]
        leave_callback = leave_result.messages[1]
        self.assertEqual(result_wrapper.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(struct.unpack_from('>2L', result_wrapper.payload), (0x07, 0))

        self.assertEqual(leave_callback.command, commands.CMD_LEAVE)
        self.assertEqual(leave_callback.endpoint, endpoint_one)
        self.assertEqual(struct.unpack('>L', leave_callback.payload)[0], guest_session)
        self.assertEqual(leave_callback.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)

    def test_lobby_leave_notifies_remaining_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50114)
        endpoint_two = Endpoint(host='127.0.0.2', port=50115)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        leaver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, leaver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, host_session, sequence=4, room_name='lobby-leave-callback-room')
        _join_room(engine, endpoint_two, leaver_session, room_id=room_id, sequence=4)

        leave_request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=leaver_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )
        leave_result = engine.handle_datagram(_encode(leave_request), endpoint_two)
        self.assertFalse(leave_result.errors)
        self.assertEqual(len(leave_result.messages), 2)

        result_wrapper = leave_result.messages[0]
        callback = leave_result.messages[1]
        self.assertEqual(result_wrapper.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(result_wrapper.endpoint, endpoint_two)
        self.assertEqual(struct.unpack_from('>2L', result_wrapper.payload), (0x07, 0))

        self.assertEqual(callback.command, commands.CMD_LEAVE)
        self.assertEqual(callback.endpoint, endpoint_one)
        self.assertEqual(callback.session_id, host_session)
        self.assertEqual(callback.type_flags & FLAG_RESPONSE, FLAG_RESPONSE)
        self.assertEqual(callback.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(struct.unpack('>L', callback.payload)[0], leaver_session)

    def test_send_subcommand_8006_broadcasts_to_other_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50030)
        endpoint_two = Endpoint(host='127.0.0.2', port=50031)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-game')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        game_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x8006) + b'\x00' * 12,
        )
        game_result = engine.handle_datagram(_encode(game_request), endpoint_one)
        self.assertFalse(game_result.errors)
        self.assertEqual(len(game_result.messages), 2)

        ack = game_result.messages[0]
        relay = game_result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 5)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(relay.payload, game_request.payload)
        self.assertEqual(
            relay.type_flags & (FLAG_ROOM | FLAG_RELIABLE),
            FLAG_ROOM | FLAG_RELIABLE,
        )
        self.assertEqual(relay.type_flags & FLAG_RESPONSE, 0)

    def test_send_subcommand_8001_broadcasts_to_all_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50090)
        endpoint_two = Endpoint(host='127.0.0.2', port=50091)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-start')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        game_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x8001),
        )
        game_result = engine.handle_datagram(_encode(game_request), endpoint_one)
        self.assertFalse(game_result.errors)
        self.assertEqual(len(game_result.messages), 3)

        ack = game_result.messages[0]
        relays = game_result.messages[1:]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertTrue(all(message.command == commands.CMD_SEND for message in relays))
        self.assertEqual({message.endpoint for message in relays}, {endpoint_one, endpoint_two})
        self.assertEqual({message.session_id for message in relays}, {sender_session, receiver_session})
        self.assertTrue(all(message.payload == game_request.payload for message in relays))
        self.assertTrue(all((message.type_flags & FLAG_MULTI) == 0 for message in relays))
        self.assertTrue(
            all(
                (message.type_flags & (FLAG_ROOM | FLAG_RELIABLE))
                == (FLAG_ROOM | FLAG_RELIABLE)
                for message in relays
            )
        )
        self.assertTrue(all((message.type_flags & FLAG_RESPONSE) == 0 for message in relays))

    def test_send_subcommand_0658_relays_to_other_room_members_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50098)
        endpoint_two = Endpoint(host='127.0.0.2', port=50099)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-finish')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        game_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
        )
        game_result = engine.handle_datagram(_encode(game_request), endpoint_one)
        self.assertFalse(game_result.errors)
        self.assertEqual(len(game_result.messages), 2)

        ack = game_result.messages[0]
        relay = game_result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(relay.payload, game_request.payload)
        self.assertEqual(relay.type_flags & FLAG_MULTI, 0)
        self.assertEqual(
            relay.type_flags & (FLAG_ROOM | FLAG_RELIABLE),
            FLAG_ROOM | FLAG_RELIABLE,
        )
        self.assertEqual(relay.type_flags & FLAG_RESPONSE, 0)

    def test_beta1_relay_drops_the_ack_the_sender_carried_for_the_server(self) -> None:
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaBeta1Plugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50098)
        endpoint_two = Endpoint(host='127.0.0.2', port=50099)
        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-ack')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        game_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE | FLAG_RESPONSE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=7,
            payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
        )
        relay = engine.handle_datagram(_encode(game_request), endpoint_one).messages[1]

        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.type_flags, FLAG_ROOM | FLAG_RELIABLE)
        self.assertEqual(relay.acknowledge_number, 0)

    def test_end_of_game_reports_emit_room_transition_8009_once_all_members_finish(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50150)
        endpoint_two = Endpoint(host='127.0.0.2', port=50151)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-post-game')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=sender_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x8001),
                )
            ),
            endpoint_one,
        )

        first_finish_detail = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=6,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x1468) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43',
        )
        first_result = engine.handle_datagram(_encode(first_finish_detail), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)

        second_finish_detail = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=receiver_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x1469) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43',
        )
        second_result = engine.handle_datagram(_encode(second_finish_detail), endpoint_two)
        self.assertFalse(second_result.errors)
        self.assertEqual(len(second_result.messages), 2)

        first_finish = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=7,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
        )
        third_result = engine.handle_datagram(_encode(first_finish), endpoint_one)
        self.assertFalse(third_result.errors)
        self.assertEqual(len(third_result.messages), 2)

        second_finish = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=receiver_session,
            sequence_number=6,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0659) + b'\x00\x00\x26\x9a',
        )
        fourth_result = engine.handle_datagram(_encode(second_finish), endpoint_two)
        second_result = fourth_result
        self.assertFalse(second_result.errors)
        self.assertEqual(len(second_result.messages), 4)

        ack = second_result.messages[0]
        relays = second_result.messages[1:2]
        transitions = second_result.messages[2:]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_two)
        self.assertTrue(all(message.command == commands.CMD_SEND for message in relays))
        self.assertEqual({message.endpoint for message in relays}, {endpoint_one})
        self.assertEqual(relays[0].session_id, sender_session)
        self.assertTrue(all(message.payload == second_finish.payload for message in relays))

        self.assertTrue(all(message.command == commands.CMD_SEND for message in transitions))
        self.assertEqual({message.endpoint for message in transitions}, {endpoint_one, endpoint_two})
        self.assertEqual({message.session_id for message in transitions}, {sender_session, receiver_session})
        self.assertTrue(all(message.payload == struct.pack('>H', 0x8009) for message in transitions))
        self.assertTrue(
            all((message.type_flags & (FLAG_ROOM | FLAG_RELIABLE)) == (FLAG_ROOM | FLAG_RELIABLE)
                for message in transitions)
        )

    def test_end_of_game_reports_do_not_emit_room_transition_before_game_start(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50152)
        endpoint_two = Endpoint(host='127.0.0.2', port=50153)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-post-game-no-start')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=sender_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x1468) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43',
                )
            ),
            endpoint_one,
        )
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_two,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=receiver_session,
                    sequence_number=5,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x1469) + b'\x00\x00\x17\x74\x01\x58\x82\x73\x01\x00\x82\x73\x01\x00\x97\x12\x4e\x43',
                )
            ),
            endpoint_two,
        )
        engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_one,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=sender_session,
                    sequence_number=6,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x0658) + b'\x00\x00\x41\x91',
                )
            ),
            endpoint_one,
        )
        result = engine.handle_datagram(
            _encode(
                SnapMessage(
                    endpoint=endpoint_two,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    packet_number=0,
                    command=commands.CMD_SEND,
                    session_id=receiver_session,
                    sequence_number=6,
                    acknowledge_number=0,
                    payload=struct.pack('>H', 0x0659) + b'\x00\x00\x26\x9a',
                )
            ),
            endpoint_two,
        )

        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)
        self.assertEqual(result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(result.messages[1].endpoint, endpoint_one)
        self.assertEqual(result.messages[1].payload, struct.pack('>H', 0x0659) + b'\x00\x00\x26\x9a')

    def test_send_unknown_subcommand_relays_to_other_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50094)
        endpoint_two = Endpoint(host='127.0.0.2', port=50095)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-unknown')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        game_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0648) + b'\x00\x00\x01\x80',
        )
        game_result = engine.handle_datagram(_encode(game_request), endpoint_one)
        self.assertFalse(game_result.errors)
        self.assertEqual(len(game_result.messages), 2)

        ack = game_result.messages[0]
        relay = game_result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(relay.payload, game_request.payload)

    def test_multi_send_does_not_force_leave_room(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50032)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        room_id = _create_room(engine, endpoint, session_id, sequence=4, room_name='room-multi')

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x80\x01',
        )
        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)
        self.assertEqual(result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(result.messages[0].endpoint, endpoint)
        self.assertEqual(result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(result.messages[1].endpoint, endpoint)
        self.assertEqual(result.messages[1].session_id, session_id)
        self.assertEqual(result.messages[1].payload, request.payload)
        self.assertEqual(
            result.messages[1].type_flags & (FLAG_ROOM | FLAG_RELIABLE),
            FLAG_ROOM | FLAG_RELIABLE,
        )
        self.assertEqual(result.messages[1].type_flags & FLAG_RESPONSE, 0)

        session = engine._sessions.get(session_id)  # noqa: SLF001
        self.assertIsNotNone(session)
        self.assertEqual(session.room_id, room_id)

    def test_multi_send_subcommand_8001_broadcasts_to_all_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50035)
        endpoint_two = Endpoint(host='127.0.0.2', port=50036)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-start-multi')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        outer = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x80\x01',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0012,
        )
        embedded = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_CHANGE_ATTRIBUTE,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'STAT\xc0\x00\x00\x00',
        )
        result = engine.handle_datagram(_encode_many([outer, embedded]), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 4)

        # The embedded result is reliable, so the outer packet also gets its bare ACK.
        ack = result.messages[0]
        relays = result.messages[1:3]
        change = result.messages[3]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(ack.acknowledge_number, 5)
        self.assertTrue(all(message.command == commands.CMD_SEND for message in relays))
        self.assertEqual({message.endpoint for message in relays}, {endpoint_one, endpoint_two})
        self.assertEqual({message.session_id for message in relays}, {sender_session, receiver_session})
        self.assertTrue(all(message.payload == outer.payload for message in relays))
        self.assertTrue(all((message.type_flags & FLAG_MULTI) == 0 for message in relays))
        self.assertEqual(change.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(change.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(change.acknowledge_number, 5)
        self.assertEqual(struct.unpack_from('>2L', change.payload), (0x08, 0))

    def test_duplicate_reliable_multi_start_bundle_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50098)
        endpoint_two = Endpoint(host='127.0.0.2', port=50099)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-start-dup')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        outer = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x80\x01',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0012,
        )
        embedded_change = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_CHANGE_ATTRIBUTE,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'STAT\xc0\x00\x00\x00',
        )
        embedded_target = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=struct.pack('>2LH', 1, receiver_session, 0x0201),
        )

        first_result = engine.handle_datagram(
            _encode_many([outer, embedded_change, embedded_target]),
            endpoint_one,
        )
        self.assertFalse(first_result.errors)
        self.assertGreaterEqual(len(first_result.messages), 3)

        duplicate_result = engine.handle_datagram(
            _encode_many([outer, embedded_change, embedded_target]),
            endpoint_one,
        )
        self.assertFalse(duplicate_result.errors)
        # Embedded children are not run again: the first relay is already
        # retried by the server, and a re-relay would reach the peer under a new
        # sequence it cannot drop (a late `0x8008` clears the member table). The
        # requester gets a bare ACK only; its reliable answers are resent by the
        # transport until ACKed.
        self.assertEqual(len(duplicate_result.messages), 1)
        self.assertEqual(duplicate_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(duplicate_result.messages[0].acknowledge_number, 5)

    def test_duplicate_reliable_multi_start_bundle_does_not_rebroadcast_embedded_send(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50150)
        endpoint_two = Endpoint(host='127.0.0.2', port=50151)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-start-dup-send')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        outer = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x8006) + (b'\x00' * 45),
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x003f,
        )
        embedded_send = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x8001),
        )
        embedded_change = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_CHANGE_ATTRIBUTE,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'STAT\xc0\x00\x00\x00',
        )

        first_result = engine.handle_datagram(
            _encode_many([outer, embedded_send, embedded_change]),
            endpoint_one,
        )
        self.assertFalse(first_result.errors)
        self.assertGreaterEqual(len(first_result.messages), 3)
        self.assertGreaterEqual(
            sum(1 for message in first_result.messages if message.command == commands.CMD_SEND),
            1,
        )

        duplicate_result = engine.handle_datagram(
            _encode_many([outer, embedded_send, embedded_change]),
            endpoint_one,
        )
        self.assertFalse(duplicate_result.errors)
        # No relay reaches a peer again, and the sender gets a bare ACK only.
        self.assertEqual([message.command for message in duplicate_result.messages], [commands.CMD_ACK])

    def test_multi_send_subcommand_1468_relays_to_other_room_members_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50100)
        endpoint_two = Endpoint(host='127.0.0.2', port=50101)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-finish-multi')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x1468) + b'\x00\x00\x41\x84',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0016,
        )
        result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        ack = result.messages[0]
        relay = result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(relay.payload, request.payload)
        self.assertEqual(relay.type_flags & FLAG_MULTI, 0)

    def test_multi_send_unknown_subcommand_relays_to_other_room_members(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50096)
        endpoint_two = Endpoint(host='127.0.0.2', port=50097)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-unknown-multi')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>H', 0x0648) + b'\x00\x00\x00@',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0016,
        )
        result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        ack = result.messages[0]
        relay = result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(relay.payload, request.payload)
        self.assertEqual(relay.type_flags & FLAG_MULTI, 0)

    def test_multi_send_embedded_seq_zero_send_is_dispatched(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50120)
        endpoint_two = Endpoint(host='127.0.0.2', port=50121)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-embedded-seq0')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        outer = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=bytes.fromhex('064900000880'),
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0016,
        )
        embedded = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=bytes.fromhex(
                '40390000089c1820800c0000000000000000000000000000'
                '000000000000000000000000000000000000000000000000'
                '0000000000000000000000000000'
            ),
        )

        result = engine.handle_datagram(_encode_many([outer, embedded]), endpoint_one)
        self.assertFalse(result.errors)
        sender_acks = [
            message for message in result.messages
            if message.command == commands.CMD_ACK and message.endpoint == endpoint_one
        ]
        self.assertEqual(len(sender_acks), 1)

        relays = [
            message for message in result.messages
            if message.command == commands.CMD_SEND and message.endpoint == endpoint_two
        ]
        self.assertEqual(len(relays), 2)
        self.assertEqual(relays[0].payload, outer.payload)
        self.assertEqual(relays[1].payload, embedded.payload)

    def test_multi_room_relay_follow_up_send_gets_a_bare_ack_and_a_reliable_leave_wrapper(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50122)
        endpoint_two = Endpoint(host='127.0.0.2', port=50123)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-beta1-exit')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        outer = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELAY | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2B5s4s3s', 5, 4, b'test\n', b'team', b'one'),
        )
        embedded_send = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELAY | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=struct.pack('>2B5s4s3s', 5, 4, b'test\n', b'team', b'two'),
        )
        embedded_leave = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=sender_session,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'',
        )

        result = engine.handle_datagram(_encode_many([outer, embedded_send, embedded_leave]), endpoint_one)
        self.assertFalse(result.errors)

        sender_acks = [
            message for message in result.messages
            if message.command == commands.CMD_ACK and message.endpoint == endpoint_one
        ]
        # The reliable leave wrapper may wait behind the send window; the bare
        # ACK retires the outer packet at once.
        self.assertEqual([ack.acknowledge_number for ack in sender_acks], [5])

        relays = [
            message for message in result.messages
            if message.command == commands.CMD_SEND and message.endpoint == endpoint_two
        ]
        self.assertEqual(len(relays), 2)
        self.assertEqual(relays[0].payload, outer.payload)
        self.assertEqual(relays[1].payload, embedded_send.payload)

        leave_results = [
            message for message in result.messages
            if message.command == commands.CMD_RESULT_WRAPPER and message.endpoint == endpoint_one
        ]
        self.assertEqual(len(leave_results), 1)
        self.assertEqual(leave_results[0].acknowledge_number, 5)
        self.assertEqual(leave_results[0].type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(struct.unpack_from('>2L', leave_results[0].payload), (0x07, 0))

        leave_callbacks = [
            message for message in result.messages
            if message.command == commands.CMD_LEAVE and message.endpoint == endpoint_two
        ]
        self.assertEqual(len(leave_callbacks), 1)
        self.assertEqual(struct.unpack('>L', leave_callbacks[0].payload)[0], sender_session)

    def test_multi_send_subcommand_8002_leaves_room(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50033)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        _create_room(engine, endpoint, session_id, sequence=4, room_name='room-exit')

        outer = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x80\x02',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0012,
        )
        embedded_leave = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'',
        )
        result = engine.handle_datagram(_encode_many([outer, embedded_leave]), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        # The embedded result is reliable, so the outer packet also gets its bare ACK.
        ack = result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint)
        self.assertEqual(ack.acknowledge_number, 5)
        leave_result = result.messages[1]
        self.assertEqual(leave_result.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(leave_result.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(leave_result.endpoint, endpoint)
        self.assertEqual(leave_result.session_id, session_id)
        self.assertEqual(leave_result.acknowledge_number, 5)
        self.assertEqual(struct.unpack_from('>2L', leave_result.payload), (0x07, 0))

        session = engine._sessions.get(session_id)  # noqa: SLF001
        self.assertIsNotNone(session)
        self.assertEqual(session.room_id, 0)

    def test_multi_send_subcommand_8001_embedded_change_attribute_acks_outer_sequence(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50034)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        _create_room(engine, endpoint, session_id, sequence=4, room_name='room-start')

        outer = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'\x80\x01',
            size_word_override=(FLAG_ROOM | FLAG_MULTI | FLAG_RELIABLE) | 0x0012,
        )
        embedded = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_CHANGE_ATTRIBUTE,
            session_id=session_id,
            sequence_number=0,
            acknowledge_number=0,
            payload=b'STAT\xc0\x00\x00\x00',
        )
        result = engine.handle_datagram(_encode_many([outer, embedded]), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 3)

        # The embedded result is reliable, so the outer packet also gets its bare ACK.
        ack = result.messages[0]
        relay = result.messages[1]
        change = result.messages[2]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint)
        self.assertEqual(ack.acknowledge_number, 5)
        self.assertEqual(relay.command, commands.CMD_SEND)
        self.assertEqual(relay.endpoint, endpoint)
        self.assertEqual(relay.session_id, session_id)
        self.assertEqual(relay.payload, outer.payload)
        self.assertEqual(relay.type_flags & FLAG_MULTI, 0)
        self.assertEqual(change.command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(change.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(change.acknowledge_number, 5)
        self.assertEqual(struct.unpack_from('>2L', change.payload), (0x08, 0))

    def test_send_target_subcommand_8001_relays_to_target(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50037)
        endpoint_two = Endpoint(host='127.0.0.2', port=50038)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-target')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2LH', 1, receiver_session, 0x8001),
        )
        result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        ack = result.messages[0]
        relay = result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND_TARGET)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(struct.unpack('>2LH', relay.payload), (1, 0, 0x8001))
        self.assertEqual(relay.sequence_number, 0)
        # Game packet targets stay `0xa000` (slot 19, `0x002eda28`).
        self.assertEqual(relay.type_flags, FLAG_ROOM | FLAG_RELIABLE)
        self.assertEqual(relay.type_flags & FLAG_RESPONSE, 0)

    def test_first_send_target_relay_continues_host_reliable_sequence_after_create_result(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50108)
        endpoint_two = Endpoint(host='127.0.0.2', port=50109)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        create_request = _build_create_room_request(
            endpoint=endpoint_one,
            session_id=sender_session,
            sequence=4,
            room_name='first-relay-seq',
        )
        create_result = engine.handle_datagram(_encode(create_request), endpoint_one)
        self.assertFalse(create_result.errors)
        create_wrapper = create_result.messages[0]
        # The create result opens the host's reliable stream at sequence 0.
        self.assertEqual(create_wrapper.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(create_wrapper.sequence_number, 0)
        _, room_id = struct.unpack_from('>2L', create_wrapper.payload)
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_two,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=receiver_session,
            sequence_number=12,
            acknowledge_number=0,
            payload=struct.pack('>2LHLB', 1, sender_session, 0x8102, receiver_session, 1),
        )
        result = engine.handle_datagram(_encode(request), endpoint_two)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)
        relay = result.messages[1]
        self.assertEqual(relay.command, commands.CMD_SEND_TARGET)
        self.assertEqual(relay.endpoint, endpoint_one)
        # Contiguous reliable stream: after the reliable join callback, the
        # relay is the host's next reliable packet.
        self.assertEqual(relay.type_flags & FLAG_RELIABLE, FLAG_RELIABLE)
        self.assertEqual(relay.sequence_number, create_wrapper.sequence_number + 2)

    def test_send_target_subcommand_8103_relays_to_target(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50092)
        endpoint_two = Endpoint(host='127.0.0.2', port=50093)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-target-8103')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2LHLB', 1, receiver_session, 0x8103, sender_session, 1),
        )
        result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        ack = result.messages[0]
        relay = result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND_TARGET)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        self.assertEqual(
            struct.unpack('>2LHLB', relay.payload),
            (1, 0, 0x8103, sender_session, 1),
        )

    def test_send_target_unknown_subcommand_relays_with_zeroed_target_slot(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50098)
        endpoint_two = Endpoint(host='127.0.0.2', port=50099)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='room-target-unknown')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2LH', 1, receiver_session, 0x9234) + b'\x12\x34\x56\x78',
        )
        result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 2)

        ack = result.messages[0]
        relay = result.messages[1]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(relay.command, commands.CMD_SEND_TARGET)
        self.assertEqual(relay.endpoint, endpoint_two)
        self.assertEqual(relay.session_id, receiver_session)
        expected_payload = request.payload[:4] + struct.pack('>L', 0) + request.payload[8:]
        self.assertEqual(relay.payload, expected_payload)

    def test_create_room_rejects_when_lobby_reaches_configured_room_limit(self) -> None:
        config = replace(
            self._config,
            server=replace(self._config.server, max_rooms_per_lobby=3),
        )
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50040)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        for index in range(config.server.max_rooms_per_lobby):
            room_id = _create_room(engine, endpoint, session_id, sequence=4 + index, room_name=f'r{index}')
            self.assertGreater(room_id, 0)

        overflow_request = _build_create_room_request(
            endpoint=endpoint,
            session_id=session_id,
            sequence=4 + config.server.max_rooms_per_lobby,
            room_name='overflow',
        )
        overflow_result = engine.handle_datagram(_encode(overflow_request), endpoint)
        self.assertFalse(overflow_result.errors)
        self.assertEqual(len(overflow_result.messages), 1)
        self.assertEqual(overflow_result.messages[0].command, commands.CMD_RESULT_ERROR)
        self.assertEqual(
            struct.unpack_from('>2L', overflow_result.messages[0].payload),
            (0x04, RESULT_ERROR_CODE_GENERIC),
        )

    def test_room_join_rejects_when_global_player_cap_is_reached(self) -> None:
        config = replace(
            self._config,
            server=replace(self._config.server, max_players_per_room=2),
        )
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50043)
        endpoint_two = Endpoint(host='127.0.0.2', port=50044)
        endpoint_three = Endpoint(host='127.0.0.3', port=50045)

        host_session = _create_session_via_login(engine, endpoint_one, 'test')
        guest_session = _create_session_via_login(engine, endpoint_two, 'test')
        overflow_session = _create_session_via_login(engine, endpoint_three, 'test')

        _join_lobby(engine, endpoint_one, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, guest_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_three, overflow_session, lobby_id=1, sequence=3)

        create_request = _build_create_room_request(
            endpoint=endpoint_one,
            session_id=host_session,
            sequence=4,
            room_name='cap-room',
            max_players=8,
        )
        create_result = engine.handle_datagram(_encode(create_request), endpoint_one)
        self.assertFalse(create_result.errors)
        self.assertEqual(len(create_result.messages), 1)
        _, room_id = struct.unpack_from('>2L', create_result.messages[0].payload)
        self.assertGreater(room_id, 0)

        query_request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_QUERY_GAME_ROOMS,
            session_id=host_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )
        query_result = engine.handle_datagram(_encode(query_request), endpoint_one)
        self.assertFalse(query_result.errors)
        self.assertEqual(len(query_result.messages), 1)
        self.assertEqual(struct.unpack_from('>L', query_result.messages[0].payload, 8)[0], 1)
        self.assertEqual(struct.unpack_from('>L', query_result.messages[0].payload, 40)[0], 2)

        _join_room(engine, endpoint_two, guest_session, room_id=room_id, sequence=6)

        overflow_join = SnapMessage(
            endpoint=endpoint_three,
            type_flags=FLAG_ROOM,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=overflow_session,
            sequence_number=6,
            acknowledge_number=0,
            payload=struct.pack('>L', room_id),
        )
        overflow_result = engine.handle_datagram(_encode(overflow_join), endpoint_three)
        self.assertFalse(overflow_result.errors)
        self.assertEqual(len(overflow_result.messages), 1)
        self.assertEqual(overflow_result.messages[0].command, commands.CMD_RESULT_ERROR)
        self.assertEqual(
            struct.unpack_from('>L', overflow_result.messages[0].payload, 4)[0],
            RESULT_ERROR_CODE_GENERIC,
        )

        room = engine._rooms.get(room_id)  # noqa: SLF001
        assert room is not None
        self.assertEqual(room.max_players, 2)
        self.assertEqual(room.members, {host_session, guest_session})

    def test_create_room_reliable_retransmit_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50041)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        request = _build_create_room_request(
            endpoint=endpoint,
            session_id=session_id,
            sequence=4,
            room_name='dup-room',
        )
        first_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 1)
        _, first_room_id = struct.unpack_from('>2L', first_result.messages[0].payload)
        self.assertGreater(first_room_id, 0)

        second_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(second_result.errors)
        self.assertEqual(len(second_result.messages), 1)
        ack = second_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 4)

    def test_create_room_normalizes_event_no_password_sentinel(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50046)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        request = _build_create_room_request(
            endpoint=endpoint,
            session_id=session_id,
            sequence=4,
            room_name='event-room',
            room_password='No PW',
        )
        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        _, room_id = struct.unpack_from('>2L', result.messages[0].payload)
        self.assertGreater(room_id, 0)

        room = engine._rooms.get(room_id)  # noqa: SLF001
        assert room is not None
        self.assertEqual(room.password, '')

    def test_query_game_rooms_prunes_members_without_matching_session_room(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50042)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        room_id = _create_room(engine, endpoint, session_id, sequence=4, room_name='stale-room')
        self.assertGreater(room_id, 0)

        # Simulate stale persistent membership where the session no longer points to this room.
        engine._sessions.set_room(session_id, 0)  # noqa: SLF001

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_QUERY_GAME_ROOMS,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )
        result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.messages), 1)
        payload = result.messages[0].payload
        room_count = struct.unpack_from('>L', payload, 8)[0]
        self.assertEqual(room_count, 0)

    def test_transport_timeout_dissolves_room_when_host_times_out(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        host_endpoint = Endpoint(host='127.0.0.1', port=50043)
        guest_endpoint = Endpoint(host='127.0.0.1', port=50044)

        host_session = _create_session_via_login(engine, host_endpoint, 'test')
        guest_session = _create_session_via_login(engine, guest_endpoint, 'test2')
        _join_lobby(engine, host_endpoint, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, guest_endpoint, guest_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, host_endpoint, host_session, sequence=4, room_name='timeout-room')
        _join_room(engine, guest_endpoint, guest_session, room_id=room_id, sequence=4)

        messages = engine.handle_transport_timeout(host_endpoint, host_session)

        self.assertEqual(messages, [])
        self.assertIsNone(engine._sessions.get(host_session))  # noqa: SLF001
        self.assertIsNone(engine._rooms.get(room_id))  # noqa: SLF001
        guest = engine._sessions.get(guest_session)  # noqa: SLF001
        assert guest is not None
        self.assertEqual(guest.lobby_id, 1)
        self.assertEqual(guest.room_id, 0)

    def test_transport_timeout_notifies_room_host_when_guest_times_out(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        host_endpoint = Endpoint(host='127.0.0.1', port=50045)
        guest_endpoint = Endpoint(host='127.0.0.1', port=50046)

        host_session = _create_session_via_login(engine, host_endpoint, 'test')
        guest_session = _create_session_via_login(engine, guest_endpoint, 'test2')
        _join_lobby(engine, host_endpoint, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, guest_endpoint, guest_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, host_endpoint, host_session, sequence=4, room_name='timeout-room')
        _join_room(engine, guest_endpoint, guest_session, room_id=room_id, sequence=4)

        messages = engine.handle_transport_timeout(guest_endpoint, guest_session)

        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].endpoint, host_endpoint)
        self.assertEqual(messages[0].command, commands.CMD_LEAVE)
        self.assertEqual(get_u32(messages[0].payload, 0), guest_session)
        self.assertIsNone(engine._sessions.get(guest_session))  # noqa: SLF001
        room = engine._rooms.get(room_id)  # noqa: SLF001
        assert room is not None
        self.assertEqual(room.members, {host_session})

    def test_rooms_and_race_starts_are_announced(self) -> None:
        plugin = AutoModellistaPlugin()
        dispatcher = RecordingDispatcher()
        plugin.attach_webhooks(dispatcher)
        engine = SnapProtocolEngine(config=self._config, plugin=plugin)
        host = Endpoint(host='127.0.0.1', port=50049)
        guest = Endpoint(host='127.0.0.1', port=50051)
        host_session = _create_session_via_login(engine, host, 'test')
        guest_session = _create_session_via_login(engine, guest, 'test2')

        def send(endpoint: Endpoint, session_id: int, sequence: int, command: int, payload: bytes = b'') -> None:
            message = SnapMessage(
                endpoint=endpoint, type_flags=FLAG_ROOM, packet_number=0, command=command, session_id=session_id,
                sequence_number=sequence, acknowledge_number=0, payload=payload,
            )
            self.assertFalse(engine.handle_datagram(_encode(message), endpoint).errors)

        def announced() -> list[str]:
            texts = [event.content.removeprefix('>>> ') for event in dispatcher.events]
            dispatcher.events.clear()
            return texts

        _join_lobby(engine, host, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, guest, guest_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, host, host_session, sequence=4, room_name='race')
        # The second join finds the player already in the room.
        for sequence in (4, 5):
            _join_room(engine, guest, guest_session, room_id=room_id, sequence=sequence)
        for sequence in (5, 6):
            send(host, host_session, sequence, commands.CMD_SEND, struct.pack('>H', 0x8001))
        send(guest, guest_session, 6, commands.CMD_LEAVE)
        engine.handle_transport_timeout(host, host_session)
        self.assertEqual(announced(), [
            '**test** created room **race**.',
            '**test2** joined room **race**.',
            '**test, test2** started a race in room **race**.',
            # Off: too spammy.
            # '**test2** left room **race**.',
            # '**test** left room **race**.',
        ])

        # A Club Meeting is no race; a console that crashed in it logs in again.
        _join_lobby(engine, guest, guest_session, lobby_id=20, sequence=7)
        _create_room(engine, guest, guest_session, sequence=8, room_name='club')
        send(guest, guest_session, 9, commands.CMD_SEND, struct.pack('>H', 0x8001))
        relogin = SnapMessage(
            endpoint=guest, type_flags=FLAG_CHANNEL_BITS, packet_number=0, command=commands.CMD_LOGIN_TO_KICS,
            session_id=guest_session, sequence_number=10, acknowledge_number=0,
            payload=kics_login_payload('test2'),
        )
        self.assertFalse(engine.handle_datagram(_encode(relogin), guest).errors)
        self.assertEqual(announced(), ['**test2** created room **club**.'])  # , '**test2** left room **club**.'

    def test_logout_from_a_room_notifies_the_host_and_ends_the_session(self) -> None:
        # Error exits (`To_ErrorLogOut`, `to_net_warning`) log out without a room leave.
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        host_endpoint = Endpoint(host='127.0.0.1', port=50047)
        guest_endpoint = Endpoint(host='127.0.0.1', port=50048)
        host_session = _create_session_via_login(engine, host_endpoint, 'test')
        guest_session = _create_session_via_login(engine, guest_endpoint, 'test2')
        _join_lobby(engine, host_endpoint, host_session, lobby_id=1, sequence=3)
        _join_lobby(engine, guest_endpoint, guest_session, lobby_id=1, sequence=3)
        room_id = _create_room(engine, host_endpoint, host_session, sequence=4, room_name='logout-room')
        _join_room(engine, guest_endpoint, guest_session, room_id=room_id, sequence=4)

        # A spoofed logout from another host/endpoint cannot end the victim's session.
        spoof_endpoint = Endpoint(host='198.51.100.77', port=2000)
        spoof = SnapMessage(
            endpoint=spoof_endpoint, type_flags=0x3000, packet_number=0, command=commands.CMD_LOGOUT_CLIENT,
            session_id=guest_session, sequence_number=0, acknowledge_number=0,
        )
        spoof_result = engine.handle_datagram(_encode(spoof), spoof_endpoint)
        self.assertEqual(spoof_result.messages, [])
        self.assertEqual(spoof_result.reliable_restarts, [])
        self.assertIsNotNone(engine._sessions.get(guest_session))  # noqa: SLF001

        # A stale-endpoint timeout cannot end a session bound to a different endpoint.
        self.assertEqual(engine.handle_transport_timeout(Endpoint(host='127.0.0.1', port=59999), guest_session), [])
        self.assertIsNotNone(engine._sessions.get(guest_session))  # noqa: SLF001

        logout = SnapMessage(
            endpoint=guest_endpoint, type_flags=0xB000, packet_number=0, command=commands.CMD_LOGOUT_CLIENT,
            session_id=guest_session, sequence_number=5, acknowledge_number=0,
        )
        result = engine.handle_datagram(_encode(logout), guest_endpoint)

        self.assertFalse(result.errors)
        self.assertEqual([(m.endpoint, m.command) for m in result.messages], [(host_endpoint, commands.CMD_LEAVE)])
        self.assertEqual(get_u32(result.messages[0].payload, 0), guest_session)
        room = engine._rooms.get(room_id)  # noqa: SLF001
        assert room is not None
        self.assertEqual(room.members, {host_session})
        self.assertIsNone(engine._sessions.get(guest_session))  # noqa: SLF001
        self.assertIn((guest_endpoint, guest_session), result.reliable_restarts)

        # A logged-out session receives no keepalives on later ticks.
        now = engine._clock()  # noqa: SLF001
        engine._clock = lambda: now + 30.0  # noqa: SLF001
        self.assertFalse([m for m in engine.tick() if m.session_id == guest_session])

        # A duplicate or subsequent logout after the session ended is a no-op.
        again = replace(logout, sequence_number=6)
        self.assertEqual(engine.handle_datagram(_encode(again), guest_endpoint).messages, [])

    def test_duplicate_or_older_sequence_is_tolerated_for_authenticated_session(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50050)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=session_id,
            sequence_number=10,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )
        first_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 1)

        duplicate = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=session_id,
            sequence_number=10,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )
        duplicate_result = engine.handle_datagram(_encode(duplicate), endpoint)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)

        older = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS,
            packet_number=0,
            command=commands.CMD_JOIN,
            session_id=session_id,
            sequence_number=9,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )
        older_result = engine.handle_datagram(_encode(older), endpoint)
        self.assertFalse(older_result.errors)
        self.assertEqual(len(older_result.messages), 1)

    def test_duplicate_reliable_send_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50100)
        endpoint_two = Endpoint(host='127.0.0.2', port=50101)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='dup-chat-room')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        payload = struct.pack('>2B5s4s3s', 5, 4, b'test\n', b'team', b'aaa')
        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=0xA400,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=payload,
        )

        first_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        self.assertEqual(first_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(first_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(first_result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(first_result.messages[1].endpoint, endpoint_two)

        duplicate_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        self.assertEqual(duplicate_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(duplicate_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(duplicate_result.messages[0].sequence_number, 0)
        self.assertEqual(duplicate_result.messages[0].packet_number, 0)
        self.assertEqual(duplicate_result.messages[0].acknowledge_number, 5)

    def test_duplicate_reliable_leave_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50140)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        _create_room(engine, endpoint, session_id, sequence=4, room_name='dup-leave-room')

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )

        first_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 1)
        self.assertEqual(first_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        duplicate_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        ack = duplicate_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 5)

    def test_duplicate_reliable_lobby_leave_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50141)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        request = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=23,
            acknowledge_number=0,
            payload=b'',
        )

        first_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 1)
        self.assertEqual(first_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        duplicate_result = engine.handle_datagram(_encode(request), endpoint)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        ack = duplicate_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 23)

    def test_duplicate_reliable_room_leave_does_not_repeat_peer_callback(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50142)
        endpoint_two = Endpoint(host='127.0.0.2', port=50143)

        leaver_session = _create_session_via_login(engine, endpoint_one, 'test')
        peer_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, leaver_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, peer_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, leaver_session, sequence=4, room_name='dup-leave-callback-room')
        _join_room(engine, endpoint_two, peer_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=leaver_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )

        first_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        self.assertEqual(first_result.messages[0].command, commands.CMD_RESULT_WRAPPER)
        self.assertEqual(first_result.messages[1].command, commands.CMD_LEAVE)
        self.assertEqual(first_result.messages[1].endpoint, endpoint_two)

        duplicate_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        ack = duplicate_result.messages[0]
        self.assertEqual(ack.command, commands.CMD_ACK)
        self.assertEqual(ack.endpoint, endpoint_one)
        self.assertEqual(ack.sequence_number, 0)
        self.assertEqual(ack.packet_number, 0)
        self.assertEqual(ack.acknowledge_number, 5)
        self.assertFalse(any(message.endpoint == endpoint_two for message in duplicate_result.messages))

    def test_stale_duplicate_reliable_room_leave_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50144)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        _create_room(engine, endpoint, session_id, sequence=4, room_name='stale-dup-room-leave')

        room_leave = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=5,
            acknowledge_number=0,
            payload=b'',
        )
        newer_lobby_leave = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=6,
            acknowledge_number=0,
            payload=b'',
        )

        first_result = engine.handle_datagram(_encode(room_leave), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(first_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        newer_result = engine.handle_datagram(_encode(newer_lobby_leave), endpoint)
        self.assertFalse(newer_result.errors)
        self.assertEqual(newer_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        # A stale retry is ACKed again and not run again.
        stale_duplicate = engine.handle_datagram(_encode(room_leave), endpoint)
        self.assertFalse(stale_duplicate.errors)
        self.assertEqual(len(stale_duplicate.messages), 1)
        self.assertEqual(stale_duplicate.messages[0].command, commands.CMD_ACK)
        self.assertEqual(stale_duplicate.messages[0].endpoint, endpoint)
        self.assertEqual(stale_duplicate.messages[0].sequence_number, 0)
        self.assertEqual(stale_duplicate.messages[0].packet_number, 0)
        self.assertEqual(stale_duplicate.messages[0].acknowledge_number, 5)

    def test_stale_duplicate_reliable_lobby_leave_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint = Endpoint(host='127.0.0.1', port=50145)

        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)

        first_leave = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=23,
            acknowledge_number=0,
            payload=b'',
        )
        newer_leave = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=1,
            command=commands.CMD_LEAVE,
            session_id=session_id,
            sequence_number=24,
            acknowledge_number=0,
            payload=b'',
        )

        first_result = engine.handle_datagram(_encode(first_leave), endpoint)
        self.assertFalse(first_result.errors)
        self.assertEqual(first_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        newer_result = engine.handle_datagram(_encode(newer_leave), endpoint)
        self.assertFalse(newer_result.errors)
        self.assertEqual(newer_result.messages[0].command, commands.CMD_RESULT_WRAPPER)

        # A stale retry is ACKed again and not run again.
        stale_duplicate = engine.handle_datagram(_encode(first_leave), endpoint)
        self.assertFalse(stale_duplicate.errors)
        self.assertEqual(len(stale_duplicate.messages), 1)
        self.assertEqual(stale_duplicate.messages[0].command, commands.CMD_ACK)
        self.assertEqual(stale_duplicate.messages[0].endpoint, endpoint)
        self.assertEqual(stale_duplicate.messages[0].sequence_number, 0)
        self.assertEqual(stale_duplicate.messages[0].packet_number, 0)
        self.assertEqual(stale_duplicate.messages[0].acknowledge_number, 23)

    def test_duplicate_reliable_send_target_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50102)
        endpoint_two = Endpoint(host='127.0.0.2', port=50103)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='dup-target-room')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=FLAG_ROOM | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_SEND_TARGET,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2LH', 1, receiver_session, 0x8103),
        )

        first_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        self.assertEqual(first_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(first_result.messages[1].command, commands.CMD_SEND_TARGET)
        self.assertEqual(first_result.messages[1].endpoint, endpoint_two)

        duplicate_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        self.assertEqual(duplicate_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(duplicate_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(duplicate_result.messages[0].sequence_number, 0)
        self.assertEqual(duplicate_result.messages[0].packet_number, 0)
        self.assertEqual(duplicate_result.messages[0].acknowledge_number, 5)

    def test_duplicate_reliable_send_response_flag_is_ack_only(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50104)
        endpoint_two = Endpoint(host='127.0.0.2', port=50105)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='dup-game-room')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=0xE000,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=1619,
            payload=bytes.fromhex(
                '4020000029f44027e8147f3f68d78e3d'
                '17514c42d025dd448a9085be8ed20341'
                '00000000050005008d7ca93eca326140'
                '2dea384030fc0880f0ce71bdf73012bf'
            ),
        )

        first_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        self.assertEqual(first_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(first_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(first_result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(first_result.messages[1].endpoint, endpoint_two)

        duplicate = SnapMessage(
            endpoint=endpoint_one,
            type_flags=0xE000,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=1621,
            payload=request.payload,
        )

        duplicate_result = engine.handle_datagram(_encode(duplicate), endpoint_one)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 1)
        self.assertEqual(duplicate_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(duplicate_result.messages[0].endpoint, endpoint_one)

    def test_duplicate_reliable_send_replays_when_sequence_guard_is_bypassed(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        endpoint_one = Endpoint(host='127.0.0.1', port=50106)
        endpoint_two = Endpoint(host='127.0.0.2', port=50107)

        sender_session = _create_session_via_login(engine, endpoint_one, 'test')
        receiver_session = _create_session_via_login(engine, endpoint_two, 'test')
        _join_lobby(engine, endpoint_one, sender_session, lobby_id=1, sequence=3)
        _join_lobby(engine, endpoint_two, receiver_session, lobby_id=1, sequence=3)

        room_id = _create_room(engine, endpoint_one, sender_session, sequence=4, room_name='dup-cache-room')
        _join_room(engine, endpoint_two, receiver_session, room_id=room_id, sequence=4)

        request = SnapMessage(
            endpoint=endpoint_one,
            type_flags=0xA400,
            packet_number=0,
            command=commands.CMD_SEND,
            session_id=sender_session,
            sequence_number=5,
            acknowledge_number=0,
            payload=struct.pack('>2B5s4s3s', 5, 4, b'test\n', b'team', b'aaa'),
        )

        first_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(first_result.errors)
        self.assertEqual(len(first_result.messages), 2)
        self.assertEqual(first_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(first_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(first_result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(first_result.messages[1].endpoint, endpoint_two)

        with patch.object(engine._sessions, 'accept_incoming', return_value=ReliableReceipt.DELIVER):  # noqa: SLF001
            duplicate_result = engine.handle_datagram(_encode(request), endpoint_one)
        self.assertFalse(duplicate_result.errors)
        self.assertEqual(len(duplicate_result.messages), 2)
        self.assertEqual(duplicate_result.messages[0].command, commands.CMD_ACK)
        self.assertEqual(duplicate_result.messages[0].endpoint, endpoint_one)
        self.assertEqual(duplicate_result.messages[1].command, commands.CMD_SEND)
        self.assertEqual(duplicate_result.messages[1].endpoint, endpoint_two)

    def test_router_contains_all_snapsi_handler_commands(self) -> None:
        config = self._config
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        registered = set(engine._router._handlers.keys())  # noqa: SLF001

        expected_from_snapsi = {
            commands.CMD_LOGIN_CLIENT,
            commands.CMD_BOOTSTRAP_LOGIN_SWAN_CHECK,
            commands.CMD_LOGIN_TO_KICS,
            commands.CMD_SEND_ECHO,
            commands.CMD_LOGOUT_CLIENT,
            commands.CMD_QUERY_LOBBIES,
            commands.CMD_QUERY_ATTRIBUTE,
            commands.CMD_JOIN,
            commands.CMD_LEAVE,
            commands.CMD_SEND,
            commands.CMD_SEND_TARGET,
            commands.CMD_QUERY_GAME_ROOMS,
            commands.CMD_QUERY_USER,
            commands.CMD_CREATE_GAME_ROOM,
            commands.CMD_CHANGE_USER_STATUS,
            commands.CMD_CHANGE_USER_PROPERTY,
            commands.CMD_CHANGE_ATTRIBUTE,
        }
        self.assertTrue(expected_from_snapsi.issubset(registered))


    def test_room_list_is_one_reply_that_fits_the_client_receive_buffer(self) -> None:
        # `ResultQueryRoomsCallBack2` reads `+8` as a cumulative end index and
        # Beta1 blanks its table on every call, so the list cannot be paged: it
        # must fit the 896-byte receive buffer in one reply.
        engine = SnapProtocolEngine(config=self._config, plugin=AutoModellistaPlugin())
        self.addCleanup(engine.close)
        endpoint = Endpoint(host='127.0.0.1', port=50100)
        session_id = _create_session_via_login(engine, endpoint, 'test')
        _join_lobby(engine, endpoint, session_id, lobby_id=1, sequence=3)
        for index in range(30):
            engine._rooms.create_room(  # noqa: SLF001
                name=f'room{index}', password='', rules=0, max_players=8, lobby_id=1, host_session_id=0x1000 + index,
            )
        query = SnapMessage(
            endpoint=endpoint,
            type_flags=FLAG_CHANNEL_BITS | FLAG_RELIABLE,
            packet_number=0,
            command=commands.CMD_QUERY_GAME_ROOMS,
            session_id=session_id,
            sequence_number=4,
            acknowledge_number=0,
            payload=struct.pack('>L', 1),
        )

        with patch('opensnap.plugins.automodellista.plugin._prune_stale_rooms_in_lobby'):
            replies = engine.handle_datagram(_encode(query), endpoint).messages

        self.assertEqual(len(replies), 1)
        self.assertEqual(struct.unpack_from('>L', replies[0].payload, 8)[0], 24)
        self.assertLessEqual(len(_encode(replies[0])), 896)

    def test_session_without_plugin_idle_limit_ends_at_the_ceiling(self) -> None:
        config = replace(self._config, server=replace(self._config.server, session_max_idle_seconds=7200.0))
        engine = SnapProtocolEngine(config=config, plugin=AutoModellistaPlugin())
        now = [1000.0]
        engine._clock = lambda: now[0]  # noqa: SLF001
        session_id = _create_session_via_login(engine, Endpoint(host='127.0.0.1', port=50000), 'test')
        engine._sessions.get(session_id).last_inbound_at = now[0]  # noqa: SLF001

        now[0] += 7199.0
        engine.tick()
        self.assertIsNotNone(engine._sessions.get(session_id))  # noqa: SLF001
        now[0] += 1.0
        engine.tick()
        self.assertIsNone(engine._sessions.get(session_id))  # noqa: SLF001

    def test_bootstrap_forgets_idle_sessions_but_keeps_their_handoff(self) -> None:
        engine = SnapProtocolEngine(config=self._config, role='bootstrap')
        now = [1000.0]
        engine._clock = lambda: now[0]  # noqa: SLF001
        session_id = _create_session_via_login(engine, Endpoint(host='127.0.0.1', port=50000), 'test')
        engine._sessions.get(session_id).last_inbound_at = now[0]  # noqa: SLF001

        now[0] += self._config.server.session_max_idle_seconds
        self.assertEqual(engine.tick(), [])
        self.assertIsNone(engine._sessions.get(session_id))  # noqa: SLF001
        self.assertIsNotNone(engine._handoffs.get(session_id))  # noqa: SLF001

def _encode(message: SnapMessage) -> bytes:
    """Encode request message as datagram."""

    from opensnap.protocol.codec import encode_messages

    return encode_messages([message])


def _encode_many(messages: list[SnapMessage]) -> bytes:
    """Encode multiple request messages in one datagram."""

    from opensnap.protocol.codec import encode_messages

    return encode_messages(messages)


def _create_session_via_login(engine: SnapProtocolEngine, endpoint: Endpoint, username: str) -> int:
    """Create session by issuing login-client command."""

    login_request = SnapMessage(
        endpoint=endpoint,
        type_flags=FLAG_CHANNEL_BITS,
        packet_number=0,
        command=commands.CMD_LOGIN_CLIENT,
        session_id=0,
        sequence_number=0,
        acknowledge_number=0,
        payload=login_client_payload(username.encode('utf-8')),
    )
    result = engine.handle_datagram(_encode(login_request), endpoint)
    assert not result.errors
    assert result.messages
    return result.messages[0].session_id


def _join_lobby(
    engine: SnapProtocolEngine,
    endpoint: Endpoint,
    session_id: int,
    *,
    lobby_id: int,
    sequence: int,
) -> None:
    """Join one lobby for a session."""

    request = SnapMessage(
        endpoint=endpoint,
        type_flags=FLAG_CHANNEL_BITS,
        packet_number=0,
        command=commands.CMD_JOIN,
        session_id=session_id,
        sequence_number=sequence,
        acknowledge_number=0,
        payload=struct.pack('>L', lobby_id),
    )
    result = engine.handle_datagram(_encode(request), endpoint)
    assert not result.errors


def _join_room(
    engine: SnapProtocolEngine,
    endpoint: Endpoint,
    session_id: int,
    *,
    room_id: int,
    sequence: int,
) -> None:
    """Join one room for a session."""

    request = SnapMessage(
        endpoint=endpoint,
        type_flags=FLAG_ROOM,
        packet_number=0,
        command=commands.CMD_JOIN,
        session_id=session_id,
        sequence_number=sequence,
        acknowledge_number=0,
        payload=struct.pack('>L', room_id),
    )
    result = engine.handle_datagram(_encode(request), endpoint)
    assert not result.errors
    assert result.messages
    assert result.messages[0].command == commands.CMD_RESULT_WRAPPER


def _create_room(
    engine: SnapProtocolEngine,
    endpoint: Endpoint,
    session_id: int,
    *,
    sequence: int,
    room_name: str,
) -> int:
    """Create one room and return room id."""

    request = _build_create_room_request(
        endpoint=endpoint,
        session_id=session_id,
        sequence=sequence,
        room_name=room_name,
    )
    result = engine.handle_datagram(_encode(request), endpoint)
    assert not result.errors
    assert result.messages
    payload = result.messages[0].payload
    subcommand, value = struct.unpack_from('>2L', payload)
    assert subcommand == 0x04
    assert value > 0
    return value


def _build_create_room_request(
    *,
    endpoint: Endpoint,
    session_id: int,
    sequence: int,
    room_name: str,
    max_players: int = 4,
    room_password: str = 'pw',
) -> SnapMessage:
    """Build create-room request payload."""

    payload = bytearray(0x2C)
    payload[0:16] = room_name.encode('utf-8')[:16].ljust(16, b'\x00')
    struct.pack_into('>L', payload, 0x10, max_players)
    payload[0x14:0x24] = room_password.encode('utf-8')[:16].ljust(16, b'\x00')
    struct.pack_into('>L', payload, 0x28, 1)
    return SnapMessage(
        endpoint=endpoint,
        type_flags=0xB000,
        packet_number=0,
        command=commands.CMD_CREATE_GAME_ROOM,
        session_id=session_id,
        sequence_number=sequence,
        acknowledge_number=0,
        payload=bytes(payload),
    )


def _build_valid_bootstrap_check_payload(bootstrap_key: bytes, proof: bytes) -> bytes:
    """Build encrypted payload accepted by bootstrap check."""

    plaintext = bytearray(136)
    plaintext[8:8 + len(proof)] = proof
    cipher = Cipher(decrepit_algorithms.Blowfish(bootstrap_key), modes.ECB(), backend=default_backend())
    encryptor = cipher.encryptor()
    padded = _pad_block(bytes(plaintext), 8)
    return encryptor.update(padded) + encryptor.finalize()


def _decrypt_blowfish(key: bytes, payload: bytes) -> bytes:
    """Decrypt test payload using Blowfish ECB."""

    cipher = Cipher(decrepit_algorithms.Blowfish(key), modes.ECB(), backend=default_backend())
    decryptor = cipher.decryptor()
    return decryptor.update(payload) + decryptor.finalize()


def _encrypt_blowfish(key: bytes, payload: bytes) -> bytes:
    """Encrypt test payload using Blowfish ECB."""

    cipher = Cipher(decrepit_algorithms.Blowfish(key), modes.ECB(), backend=default_backend())
    encryptor = cipher.encryptor()
    return encryptor.update(payload) + encryptor.finalize()


def _pad_block(payload: bytes, block_size: int) -> bytes:
    """Pad payload with null bytes."""

    missing = (-len(payload)) % block_size
    if missing == 0:
        return payload
    return payload + (b'\x00' * missing)


if __name__ == '__main__':
    unittest.main()
