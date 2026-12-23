"""Auto Modellista game plugin."""

from collections.abc import Collection
from dataclasses import replace
from functools import partial
import logging
import struct

from opensnap.core.context import HandlerContext
from opensnap.core.rooms import GameRoom
from opensnap.core.router import CommandRouter
from opensnap.core.sessions import Session
from opensnap.plugins.automodellista.webhooks import AutoModellistaWebhooks
from opensnap.plugins.base import GamePlugin, SnapTitle
from opensnap.plugins.common import (
    USER_ATTRIBUTE_TOKEN,
    ack_for_request,
    ack_for_session,
    build_room_leave_callbacks,
    build_send_target_payload,
    pack_fixed,
    resolve_session,
    send_target_relay_flags,
)
from opensnap.protocol import (
    GameTags,
    PostGameReportMask,
    RoomSubcommand,
    RoomGameState,
    commands,
)
from opensnap.protocol.constants import (
    FLAG_CHANNEL_BITS,
    FLAG_ROOM,
    FLAG_MULTI,
    FOOTER_MARKER,
    FLAG_RELIABLE,
    FLAG_RESPONSE,
    RELAY_CONTEXT_MASK,
    RESULT_ERROR_CODE_GENERIC,
    RESULT_WRAPPER_STATUS_OK,
    TYPE_LOBBY_RELAY_REQUEST,
    TYPE_LOBBY_RELAY,
    TYPE_ROOM_RELAY,
)
from opensnap.protocol.fields import get_c_string, get_u16, get_u32
from opensnap.protocol.models import SnapMessage

_LOGGER = logging.getLogger('opensnap.plugins.automodellista')
# Event create-race uses this client-side sentinel when password is disabled.
# Keep room creation semantics as "no password", not literal sentinel text.
ROOM_PASSWORD_EMPTY_SENTINELS = frozenset({'No PW'})
# (876 - 12) // 36. `ResultQueryRoomsCallBack2` (release `0x286c80`, Beta1
# `0x2c8e10`) reads `+8` as a cumulative end index and Beta1 blanks all 50
# entries on every call, so the list is one reply that fits the 896-byte
# receive buffer.
MAX_LISTED_ROOMS = 24
# Club Meeting shares cars on its own map: its start is not a race.
CLUB_MEETING_LOBBY_ID = 20


class AutoModellistaPlugin(GamePlugin):
    """Command handlers for Auto Modellista behavior."""

    name = 'automodellista'
    # `SLUS_206.42` (`0x00278a34`) and `SLUS_280.31` pass title code 0xCAAD.
    snap_titles = (SnapTitle(title_code=0xCAAD, footer_marker=FOOTER_MARKER, name='Auto Modellista'),)
    # Room join and leave callbacks (`kkJoinGameRoomCallBack` 0x002a0750,
    # `kkLeaveGameRoomCallBack` 0x002a08d0) are reliable. The host's member
    # slots (`g+9856`) gain a joiner only from the join callback, which also
    # starts the joiner's sync (`0x8005`, 0x002a08b0; the joiner leaves after
    # 1200 frames without it, `lbc_in_room_01` 0x0028a0f8), and lose one only
    # from the leave callback: a missed leave leaves a slot whose ready flag
    # never comes, so each race start waits out 1200 frames
    # (`lbc_game_ready_01` 0x0028b460..0x0028b534). The SDK drops an
    # unreliable packet that is lost or arrives after a newer one
    # (`kkReceiveExtentCheck` 0x002f5028); a reliable one is ACKed, delivered
    # once and in order (0x002f4d08..0x002f4fac), and dispatched the same way,
    # `0x4000` being stripped before dispatch (0x002ee73c). The host inserts a
    # joiner without a duplicate check (0x002a07e8..0x002a0850), so the
    # callback is never sent twice under new sequences.
    room_callback_flags = FLAG_ROOM | FLAG_RESPONSE | FLAG_RELIABLE
    lobby_chat_flags = TYPE_LOBBY_RELAY | FLAG_RESPONSE
    room_chat_flags = TYPE_ROOM_RELAY | FLAG_RESPONSE
    webhooks_class = AutoModellistaWebhooks
    webhooks: AutoModellistaWebhooks

    def __init__(self) -> None:
        self._room_game_states: dict[int, RoomGameState] = {}
        # Track which post-game packet families each room member has reported
        # for the current game. Keys are room_id -> {session_id: bitmask}.
        self._post_game_reports: dict[int, dict[int, PostGameReportMask]] = {}
        # Rooms whose race started (`0x8001`). Unlike the post-game state, a
        # member leaving does not clear it: the others are still racing. Every
        # way out of a race leaves the room, so it holds until the room closes.
        self._started_rooms: set[int] = set()

    def register_handlers(self, router: CommandRouter, context: HandlerContext) -> None:
        """Register plugin handlers."""

        context.rooms.on_leave = partial(self._announce_leave, context)
        router.register(commands.CMD_QUERY_LOBBIES, self._handle_query_lobbies)
        router.register(commands.CMD_QUERY_ATTRIBUTE, self._handle_query_attribute)
        router.register(commands.CMD_QUERY_GAME_ROOMS, self._handle_query_game_rooms)
        router.register(commands.CMD_QUERY_USER, self._handle_query_user)
        router.register(commands.CMD_CREATE_GAME_ROOM, self._handle_create_game_room)
        router.register(commands.CMD_JOIN, self._handle_join)
        router.register(commands.CMD_LEAVE, self._handle_leave)
        router.register(commands.CMD_SEND, self._handle_send)
        router.register(commands.CMD_SEND_TARGET, self._handle_send_target)
        router.register(commands.CMD_CHANGE_USER_STATUS, self._handle_change_user_status)
        router.register(commands.CMD_CHANGE_USER_PROPERTY, self._handle_change_user_property)
        router.register(commands.CMD_CHANGE_ATTRIBUTE, self._handle_change_attribute)
        router.register(commands.CMD_LOGOUT_CLIENT, self._handle_logout)

    def on_tick(self, context: HandlerContext) -> list[SnapMessage]:
        """Drop post-game state of rooms that closed on a path that didn't reset it."""

        for room_id in self._room_game_states.keys() | self._post_game_reports.keys():
            if context.rooms.get(room_id) is None:
                self._reset_post_game_state(room_id)
        self._started_rooms = {room_id for room_id in self._started_rooms if context.rooms.get(room_id) is not None}
        return []

    def on_session_timeout(self, context: HandlerContext, session: Session) -> list[SnapMessage]:
        """Clean up room state after one client-side transport timeout."""

        room_id = session.room_id
        if room_id <= 0:
            return []

        room = context.rooms.get(room_id)
        if room is None:
            return []

        self._reset_post_game_state(room_id)
        if session.session_id == room.host_session_id:
            for member in context.sessions.list_room_members(room_id):
                if member.session_id != session.session_id:
                    context.sessions.set_room(member.session_id, 0)
            for member_session_id in tuple(room.members):
                context.rooms.leave(room_id, member_session_id)
            return []

        recipients = [
            member for member in context.sessions.list_room_members(room_id)
            if member.session_id != session.session_id
        ]
        context.rooms.leave(room_id, session.session_id)
        return build_room_leave_callbacks(
            context=context,
            leaving_session_id=session.session_id,
            recipients=recipients,
            type_flags=self.room_callback_flags,
        )

    def _handle_logout(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        """Handle `kkLogoutClient`: no reply, the same room cleanup as a timeout.

        The normal exit leaves the room and lobby first, but the error exits
        log out from wherever the client is: `To_ErrorLogOut` (e.g. from
        `Check_CallBackWait`) and `to_net_warning` (races, network select)
        reach `cpnLogoutLobbyServer` -> `kkLogoutClient` without a room leave
        (Beta1 `0x0035df80`). The session is kept, as by the core handler.
        """

        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []
        callbacks = self.on_session_timeout(context, session)
        context.sessions.set_room(session.session_id, 0)
        context.sessions.set_lobby(session.session_id, 0)
        return callbacks

    def _handle_query_lobbies(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        entries = []
        for lobby in context.lobbies.list()[: context.config.server.max_lobbies]:
            users_in = context.sessions.count_users_in_lobby(lobby.lobby_id)
            entries.append(struct.pack('>16s3L', pack_fixed(lobby.name, 16), users_in, 0, lobby.lobby_id))

        payload = struct.pack('>3L', 0, 1, len(entries)) + b''.join(entries)
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_QUERY_LOBBIES,
                payload=payload,
            )
        ]

    def _handle_query_attribute(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        channel_type = message.type_flags & FLAG_CHANNEL_BITS

        if (
            message.embedded_in_multi
            and channel_type == FLAG_CHANNEL_BITS
            and len(message.payload) >= 8
            and message.payload[4:8] == USER_ATTRIBUTE_TOKEN
        ):
            return []

        if (message.type_flags & FLAG_MULTI) and channel_type == FLAG_CHANNEL_BITS:
            # One multi-packet carries the USER count of every lobby.
            reply = context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE | FLAG_MULTI,
                command=commands.CMD_QUERY_ATTRIBUTE,
            )
            entry_flags = reply.type_flags & FLAG_RELIABLE
            return [
                replace(
                    reply,
                    payload=self._build_multi_lobby_user_query_payload(context, message, entry_flags),
                    size_word_override=reply.type_flags | 0x001C,
                )
            ]

        channel_id = get_u32(message.payload, 0)
        users_in_channel = 0

        if channel_type == FLAG_ROOM:
            _prune_stale_room_members(context, channel_id)
            room = context.rooms.get(channel_id)
            if room is not None:
                users_in_channel = len(room.members)
        elif _is_allowed_lobby_id(context, channel_id):
            users_in_channel = context.sessions.count_users_in_lobby(channel_id)

        payload = struct.pack('>L4sL', channel_id, USER_ATTRIBUTE_TOKEN, users_in_channel)
        return [
            context.reply(
                message,
                type_flags=channel_type | FLAG_RESPONSE,
                command=commands.CMD_QUERY_ATTRIBUTE,
                payload=payload,
            )
        ]

    def _handle_query_game_rooms(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        lobby_id = get_u32(message.payload, 0)
        rooms = []
        if _is_allowed_lobby_id(context, lobby_id):
            _prune_stale_rooms_in_lobby(context, lobby_id)
            rooms = context.rooms.list_for_lobby(lobby_id)[:MAX_LISTED_ROOMS]
        entries = []
        for room in rooms:
            advertised_max_players = min(room.max_players, context.config.server.max_players_per_room)
            entries.append(
                struct.pack(
                    '>16s5L',
                    pack_fixed(room.name, 16),
                    len(room.members),
                    0,
                    room.rules,
                    advertised_max_players,
                    room.room_id,
                )
            )

        payload = struct.pack('>3L', 0, 1, len(entries)) + b''.join(entries)
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_QUERY_GAME_ROOMS,
                payload=payload,
            )
        ]

    def _handle_query_user(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        if (message.type_flags & FLAG_CHANNEL_BITS) != FLAG_ROOM:
            _LOGGER.warning(
                'Rejecting query-user command from %s:%d: unsupported channel type=0x%04x.',
                message.endpoint.host,
                message.endpoint.port,
                message.type_flags,
            )
            return []

        room_id = get_u32(message.payload, 0)
        members = context.sessions.list_room_members(room_id)
        entries = []
        for session in members:
            account = context.accounts.get_by_id(session.user_id)
            team = '' if account is None else account.team
            entries.append(
                struct.pack(
                    '>16s2L32s',
                    pack_fixed(session.username, 16),
                    session.session_id,
                    32,
                    pack_fixed(team, 32),
                )
            )

        payload = struct.pack('>3L', room_id, len(entries), len(entries)) + b''.join(entries)
        return [
            context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_QUERY_USER,
                payload=payload,
            )
        ]

    def _handle_create_game_room(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []

        # A retry is only ACKed by the engine, never run again: a second result
        # would make `ResultCreateGameRoomCallBack` (`0x00288480`, Beta1
        # `0x002ca360`) clear the room member table and re-enter the room.
        if not _is_allowed_lobby_id(context, session.lobby_id):
            return [self._create_room_failure(context, message, session)]

        _prune_stale_rooms_in_lobby(context, session.lobby_id)
        room_name = get_c_string(message.payload, 0)
        room_password = _normalize_room_password(get_c_string(message.payload, 0x14))
        requested_max_players = max(get_u32(message.payload, 0x10), 1)
        max_players = min(requested_max_players, context.config.server.max_players_per_room)
        rules = get_u32(message.payload, 0x28)

        room_count = len(context.rooms.list_for_lobby(session.lobby_id))
        if room_count >= context.config.server.max_rooms_per_lobby:
            return [self._create_room_failure(context, message, session)]

        room = context.rooms.create_room(
            name=room_name,
            password=room_password,
            rules=rules,
            max_players=max_players,
            lobby_id=session.lobby_id,
            host_session_id=session.session_id,
        )
        context.sessions.set_room(session.session_id, room.room_id)
        self._reset_post_game_state(room.room_id)
        self.webhooks.room_created(session.username, room.name)
        return [self._create_room_result(context, message, session, room.room_id)]

    def _create_room_result(
        self,
        context: HandlerContext,
        message: SnapMessage,
        session: Session,
        result: int,
        command: int = commands.CMD_RESULT_WRAPPER,
    ) -> SnapMessage:
        """Build the create result (room id, or error code with `CMD_RESULT_ERROR`)."""

        return context.reply(
            message,
            type_flags=FLAG_ROOM | FLAG_RESPONSE,
            command=command,
            payload=struct.pack('>2L', GameTags.START_OK, result),
            session_id=session.session_id,
        )

    def _create_room_failure(
        self,
        context: HandlerContext,
        message: SnapMessage,
        session: Session,
    ) -> SnapMessage:
        """Refuse the create; a `CMD_RESULT_WRAPPER` would enter its word as the room id."""

        return self._create_room_result(
            context, message, session, RESULT_ERROR_CODE_GENERIC, command=commands.CMD_RESULT_ERROR
        )

    def _handle_join(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []

        if (message.type_flags & FLAG_CHANNEL_BITS) == FLAG_CHANNEL_BITS:
            if session.room_id > 0:
                context.rooms.leave(session.room_id, session.session_id)
                context.sessions.set_room(session.session_id, 0)
            lobby_id = get_u32(message.payload, 0)
            if not _is_allowed_lobby_id(context, lobby_id):
                payload = struct.pack('>2L', GameTags.GAME_START, RESULT_ERROR_CODE_GENERIC)
                return [
                    context.reply(
                        message,
                        type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                        command=commands.CMD_RESULT_ERROR,
                        payload=payload,
                        session_id=session.session_id,
                    )
                ]
            context.sessions.set_lobby(session.session_id, lobby_id)
            context.sessions.set_room(session.session_id, 0)
            payload = struct.pack('>2L', GameTags.GAME_START, RESULT_WRAPPER_STATUS_OK)
            return [
                context.reply(
                    message,
                    type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                    command=commands.CMD_RESULT_WRAPPER,
                    payload=payload,
                    session_id=session.session_id,
                )
            ]

        if (message.type_flags & FLAG_CHANNEL_BITS) == FLAG_ROOM:
            room_id = get_u32(message.payload, 0)
            _prune_stale_room_members(context, room_id)
            room = context.rooms.get(room_id)

            # An already-in-room join stays idempotent and returns wrapper-only.
            if room is not None and session.room_id == room_id and session.session_id in room.members:
                payload = struct.pack('>2L', GameTags.GAME_START, RESULT_WRAPPER_STATUS_OK)
                return [
                    context.reply(
                        message,
                        type_flags=FLAG_ROOM | FLAG_RESPONSE,
                        command=commands.CMD_RESULT_WRAPPER,
                        payload=payload,
                        session_id=session.session_id,
                    )
                ]

            existing_members = [
                member for member in context.sessions.list_room_members(room_id)
                if member.session_id != session.session_id
            ]
            success = False
            if room is not None:
                effective_capacity = min(room.max_players, context.config.server.max_players_per_room)
                if session.session_id in room.members or len(room.members) < effective_capacity:
                    success = context.rooms.join(room_id, session.session_id)
            if success:
                context.sessions.set_room(session.session_id, room_id)
                self._reset_post_game_state(room_id)
                self.webhooks.room_joined(session.username, room.name)
                callbacks = _build_room_join_callbacks(
                    context=context,
                    joining_session=session,
                    recipients=existing_members,
                    type_flags=self.room_callback_flags,
                )
                command = commands.CMD_RESULT_WRAPPER
                payload = struct.pack('>2L', GameTags.GAME_START, RESULT_WRAPPER_STATUS_OK)
            else:
                callbacks = []
                command = commands.CMD_RESULT_ERROR
                payload = struct.pack('>2L', GameTags.GAME_START, RESULT_ERROR_CODE_GENERIC)

            outbound = [
                context.reply(
                    message,
                    type_flags=FLAG_ROOM | FLAG_RESPONSE,
                    command=command,
                    payload=payload,
                    session_id=session.session_id,
                )
            ] + callbacks
            return outbound

        _LOGGER.warning(
            'Rejecting join command from %s:%d: unsupported channel type=0x%04x.',
            message.endpoint.host,
            message.endpoint.port,
            message.type_flags,
        )
        return []

    def _handle_leave(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []

        acknowledge_number = ack_for_request(message, session)

        if (message.type_flags & FLAG_CHANNEL_BITS) == FLAG_CHANNEL_BITS:
            callbacks: list[SnapMessage] = []
            if session.room_id > 0:
                room_id = session.room_id
                recipients = [
                    member for member in context.sessions.list_room_members(room_id)
                    if member.session_id != session.session_id
                ]
                self._reset_post_game_state(room_id)
                context.rooms.leave(room_id, session.session_id)
                context.sessions.set_room(session.session_id, 0)
                callbacks = build_room_leave_callbacks(
                    context=context,
                    leaving_session_id=session.session_id,
                    recipients=recipients,
                    type_flags=self.room_callback_flags,
                )
            context.sessions.set_lobby(session.session_id, 0)
            # Even during the post-game return path, a real CMD_LEAVE must keep
            # the leave callback selector. Reusing the join selector here sends
            # the client down the join-room callback path ("Getting information").
            payload = struct.pack('>2L', GameTags.GAME_OVER, RESULT_WRAPPER_STATUS_OK)
            result_wrapper = context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_RESULT_WRAPPER,
                payload=payload,
                session_id=session.session_id,
                acknowledge_number=acknowledge_number,
            )
            return [result_wrapper] + callbacks

        if (message.type_flags & FLAG_CHANNEL_BITS) == FLAG_ROOM:
            callbacks: list[SnapMessage] = []
            room_id = session.room_id
            if room_id > 0:
                recipients = [
                    member for member in context.sessions.list_room_members(room_id)
                    if member.session_id != session.session_id
                ]
                self._reset_post_game_state(room_id)
                context.rooms.leave(room_id, session.session_id)
                context.sessions.set_room(session.session_id, 0)
                callbacks = build_room_leave_callbacks(
                    context=context,
                    leaving_session_id=session.session_id,
                    recipients=recipients,
                    type_flags=self.room_callback_flags,
                )
            # Room leave keeps the leave selector in both manual and post-game
            # flows. The post-game distinction is carried by the earlier room
            # transition packet (`0x8009`), not by changing the 0x28 selector.
            payload = struct.pack('>2L', GameTags.GAME_OVER, RESULT_WRAPPER_STATUS_OK)
            result_wrapper = context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_RESULT_WRAPPER,
                payload=payload,
                session_id=session.session_id,
                acknowledge_number=acknowledge_number,
            )
            return [result_wrapper] + callbacks

        _LOGGER.warning(
            'Rejecting leave command from %s:%d: unsupported channel type=0x%04x.',
            message.endpoint.host,
            message.endpoint.port,
            message.type_flags,
        )
        return []

    def _handle_send(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []

        # `SLUS_204.98` `kkReceiveExtentCheck` (`0x002ebff0`) and
        # `SLUS_206.42` `kkReceiveExtentCheck` (`0x002f4e9c`) assign transport
        # ACK ownership to the outer reliable packet before they enter
        # `kkRUDPTopMultiMessageHandle`.
        #
        # Beta1 host-exit uses that exact shape: one reliable multi `CMD_SEND`
        # with additional seq=0 embedded `CMD_SEND` relays plus an embedded
        # `CMD_LEAVE`. Sending separate bare ACKs for those embedded seq=0
        # sends makes the client retry the whole bundle and stall in Exit.
        #
        # Keep dispatching the embedded relays, but suppress sender ACKs for
        # those piggybacked seq=0 sends because the outer packet already owns
        # the only transport ACK in the bundle.
        suppress_sender_ack = (
            message.embedded_in_multi
            and message.sequence_number == 0
            and (message.type_flags & FLAG_RELIABLE) != 0
        )

        if message.type_flags & FLAG_MULTI:
            # Observed multi-packet room sends relay the embedded room payload
            # with the same sender/all-members policy as single CMD_SEND.
            channel = message.type_flags & FLAG_CHANNEL_BITS
            if channel == 0:
                channel = FLAG_ROOM
            responses = [context.reply(
                message,
                type_flags=channel | FLAG_RESPONSE,
                command=commands.CMD_ACK,
                session_id=session.session_id,
            )]

            if channel == FLAG_ROOM and len(message.payload) >= 2:
                responses.extend(
                    self._handle_room_game_send(
                        context=context,
                        session=session,
                        request=message,
                        type_flags=(message.type_flags & ~FLAG_MULTI),
                    )
                )

            return responses

        callback_flags = message.type_flags & RELAY_CONTEXT_MASK
        if callback_flags in (TYPE_LOBBY_RELAY, TYPE_LOBBY_RELAY_REQUEST):
            chat_payload = _build_chat_echo_payload(message.payload)
            chats = _broadcast_lobby_chat(
                context,
                session.lobby_id,
                chat_payload,
                type_flags=self.lobby_chat_flags,
                exclude_session_id=session.session_id,
                exclude_room_ids=self._started_rooms,
            )
            if suppress_sender_ack:
                return chats
            ack_to_sender = context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_ACK,
                session_id=session.session_id,
            )
            return [ack_to_sender] + chats

        if callback_flags == TYPE_ROOM_RELAY:
            chat_payload = _build_chat_echo_payload(message.payload)
            chats = _broadcast_room_chat(
                context,
                session.room_id,
                chat_payload,
                type_flags=self.room_chat_flags,
                exclude_session_id=session.session_id,
            )
            if suppress_sender_ack:
                return chats
            ack_to_sender = context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_ACK,
                session_id=session.session_id,
            )
            return [ack_to_sender] + chats

        if message.type_flags & FLAG_ROOM:
            if len(message.payload) < 2:
                _LOGGER.warning(
                    (
                        'Ignoring short room send payload from %s:%d '
                        '(type=0x%04x len=%d).'
                    ),
                    message.endpoint.host,
                    message.endpoint.port,
                    message.type_flags,
                    len(message.payload),
                )
                if suppress_sender_ack:
                    return []
                return [context.reply(
                    message,
                    type_flags=FLAG_ROOM | FLAG_RESPONSE,
                    command=commands.CMD_ACK,
                    session_id=session.session_id,
                )]

            relays = self._handle_room_game_send(
                context=context,
                session=session,
                request=message,
            )
            if suppress_sender_ack:
                return relays
            ack_to_sender = context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_ACK,
                session_id=session.session_id,
            )
            return [ack_to_sender] + relays

        _LOGGER.warning(
            'Rejecting send command from %s:%d: unsupported type=0x%04x.',
            message.endpoint.host,
            message.endpoint.port,
            message.type_flags,
        )
        return []

    def _handle_room_game_send(
        self,
        *,
        context: HandlerContext,
        session: Session,
        request: SnapMessage,
        type_flags: int | None = None,
    ) -> list[SnapMessage]:
        """Handle one room game packet using an explicit flow-tag dispatch."""

        if len(request.payload) < 2:
            return []

        subcommand = get_u16(request.payload, 0)
        tag = self.decode_room_game_tag(subcommand)
        include_sender = self.should_echo_room_game_tag(tag)
        exclude_session_id = None if include_sender else session.session_id
        broadcasts = _broadcast_room_game_packet(
            context=context,
            request=request,
            room_id=session.room_id,
            payload=request.payload,
            exclude_session_id=exclude_session_id,
            type_flags=type_flags,
        )
        transitions = self._build_post_game_transition_messages(
            context=context,
            session=session,
            tag=tag,
        )
        return broadcasts + transitions

    def _build_post_game_transition_messages(
        self,
        *,
        context: HandlerContext,
        session: Session,
        tag: GameTags | None,
    ) -> list[SnapMessage]:
        """Emit the binary-verified post-game room transition when all players finish.

        `SLUS_206.42` sends two proven post-game room packet families:
        - `0x0658..0x065f` end markers
        - `0x1468..0x146f` finish/result payloads

        The client sends distinct end-marker and finish/result packet families
        before it enters the room-exit flow. Wait until every room member has
        reported both proven families, then emit room subcommand `0x8009`,
        because `Recv_GamePacket(0x8009)` is the confirmed path into
        `To_RoomExit(2)`.

        `Recv_GamePacket` only decodes the first 16-bit subcommand before taking
        the `0x8009` branch. It does not read any trailing payload bytes in that
        branch, so the exact required wire body is the two-byte `0x8009` value.
        """

        room_id = session.room_id
        if room_id <= 0:
            return []

        if tag is GameTags.GAME_START:
            self._announce_race_start(context, session)
            self._started_rooms.add(room_id)
            self._reset_post_game_state(room_id)
            self._room_game_states[room_id] = RoomGameState.SYNC_STARTED
            return []

        room_state = self._room_game_states.get(room_id, RoomGameState.INIT)
        if room_state is RoomGameState.SYNC_STARTED and tag is None:
            self._room_game_states[room_id] = RoomGameState.IN_GAME
            room_state = RoomGameState.IN_GAME

        if room_state is RoomGameState.INIT:
            return []

        if tag is GameTags.GAME_OVER:
            room_state = RoomGameState.GAME_OVER
            self._room_game_states[room_id] = room_state

        if room_state is RoomGameState.RESULT:
            return []

        report_flag = self.post_game_report_mask(tag)
        if report_flag is PostGameReportMask.NONE:
            return []

        _prune_stale_room_members(context, room_id)
        members = context.sessions.list_room_members(room_id)
        if not members:
            self._reset_post_game_state(room_id)
            return []

        active_member_ids = {member.session_id for member in members}
        room_reports = self._post_game_reports.setdefault(room_id, {})
        for member_id in tuple(room_reports):
            if member_id not in active_member_ids:
                room_reports.pop(member_id, None)

        room_reports[session.session_id] = room_reports.get(session.session_id, PostGameReportMask.NONE) | report_flag
        if any(room_reports.get(member_id, PostGameReportMask.NONE) != PostGameReportMask.COMPLETE for member_id in active_member_ids):
            return []

        self._post_game_reports.pop(room_id, None)
        self._room_game_states[room_id] = RoomGameState.RESULT
        transition_payload = struct.pack('>H', RoomSubcommand.RESULT2)
        messages: list[SnapMessage] = []
        for member in members:
            messages.append(
                context.direct(
                    endpoint=member.endpoint,
                    session_id=member.session_id,
                    type_flags=FLAG_ROOM | FLAG_RELIABLE,
                    command=commands.CMD_SEND,
                    payload=transition_payload,
                    acknowledge_number=ack_for_session(member),
                )
            )
        return messages

    def _announce_race_start(self, context: HandlerContext, session: Session) -> None:
        """Announce a room's race once, however often its start is received."""

        room = context.rooms.get(session.room_id)
        if room is None or room.room_id in self._started_rooms or room.lobby_id == CLUB_MEETING_LOBBY_ID:
            return
        self.webhooks.race_started(
            room.name, [member.username for member in context.sessions.list_room_members(room.room_id)]
        )

    def _announce_leave(self, context: HandlerContext, room: GameRoom, session_id: int) -> None:
        session = context.sessions.get(session_id)
        if session is not None:
            # Off: too spammy.
            # self.webhooks.room_left(session.username, room.name)
            pass

    def _reset_post_game_state(self, room_id: int) -> None:
        """Drop tracked post-game state for one room."""

        self._room_game_states.pop(room_id, None)
        self._post_game_reports.pop(room_id, None)

    def _handle_send_target(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []

        # A bundle's reliable children share its one sequence (`kkSetMessage`
        # Beta1 0x002eb7a8..0x002eb850): ACKing a child as 0 sends a stray ACK,
        # which Beta1's `kkSetRevAck` (0x002ebaf4) takes as a reason to stop resending.
        response = [] if message.embedded_in_multi and message.type_flags & FLAG_RELIABLE else [
            context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_ACK,
                session_id=session.session_id,
            )
        ]

        if len(message.payload) < 10:
            _LOGGER.warning(
                'Ignoring short send-target payload from %s:%d (len=%d).',
                message.endpoint.host,
                message.endpoint.port,
                len(message.payload),
            )
            return response

        target_session_id = get_u32(message.payload, 4)
        target = context.sessions.get(target_session_id)
        if target is None:
            _LOGGER.warning(
                (
                    'Skipping send-target relay from %s:%d: '
                    'target session 0x%08x not found (sender session 0x%08x).'
                ),
                message.endpoint.host,
                message.endpoint.port,
                target_session_id,
                session.session_id,
            )
            return response

        relay_payload = build_send_target_payload(message.payload)
        if relay_payload is None:
            _LOGGER.warning(
                'Skipping send-target relay from %s:%d: payload len=%d is too short.',
                message.endpoint.host,
                message.endpoint.port,
                len(message.payload),
            )
            return response

        response.append(
            context.direct(
                endpoint=target.endpoint,
                session_id=target.session_id,
                type_flags=send_target_relay_flags(message.type_flags),
                command=commands.CMD_SEND_TARGET,
                payload=relay_payload,
                acknowledge_number=ack_for_session(target),
            )
        )
        return response

    def _handle_change_user_status(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        return self._simple_change_ack(context, message, GameTags.RESULT2)

    def _handle_change_user_property(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        return self._simple_change_ack(context, message, GameTags.RESULT)

    def _handle_change_attribute(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        return self._simple_change_ack(context, message, GameTags.JOIN_OK)

    def _simple_change_ack(
        self,
        context: HandlerContext,
        message: SnapMessage,
        callback_id: GameTags,
    ) -> list[SnapMessage]:
        session = resolve_session(context, message, _LOGGER)
        if session is None:
            return []
        acknowledge_number = ack_for_request(message, session)

        payload = struct.pack('>2L', callback_id, RESULT_WRAPPER_STATUS_OK)
        return [
            context.reply(
                message,
                type_flags=FLAG_ROOM | FLAG_RESPONSE,
                command=commands.CMD_RESULT_WRAPPER,
                payload=payload,
                session_id=session.session_id,
                acknowledge_number=acknowledge_number,
            )
        ]

    def _build_multi_lobby_user_query_payload(
        self, context: HandlerContext, message: SnapMessage, entry_flags: int
    ) -> bytes:
        lobbies = context.lobbies.list()[: context.config.server.max_lobbies]
        if not lobbies:
            return b''

        first_lobby_id = lobbies[0].lobby_id
        payload = struct.pack(
            '>L4sL',
            first_lobby_id,
            USER_ATTRIBUTE_TOKEN,
            context.sessions.count_users_in_lobby(first_lobby_id),
        )

        # Mirror the client's burst layout: the outer message carries the first
        # lobby id, then embedded entries continue with the remaining lobbies.
        # Entries carry the outer's reliable bit: `CountRUDPMessageSize`
        # (`0x2f490c`) takes only the leading run of `0x8000` entries into the
        # window, and a trailing unreliable entry is dropped against app+16
        # (`0x2f8f24`), which is why the old `0x501C` entries never reached the
        # client.
        follow_up_size_word = entry_flags | 0x501C
        for packet_number, lobby in enumerate(lobbies[1:], start=1):
            lobby_id = lobby.lobby_id
            payload += struct.pack(
                '>HBB3LL4sL',
                follow_up_size_word,
                packet_number & 0xFF,
                commands.CMD_QUERY_ATTRIBUTE,
                message.session_id,
                0,
                message.sequence_number,
                lobby_id,
                USER_ATTRIBUTE_TOKEN,
                context.sessions.count_users_in_lobby(lobby_id),
            )
        return payload


def _is_allowed_lobby_id(context: HandlerContext, lobby_id: int) -> bool:
    """Check whether a lobby id is valid under global configured lobby limits."""

    if lobby_id <= 0 or lobby_id > context.config.server.max_lobbies:
        return False
    return context.lobbies.get(lobby_id) is not None


def _prune_stale_rooms_in_lobby(context: HandlerContext, lobby_id: int) -> None:
    """Remove stale room members and empty rooms in one lobby."""

    for room in context.rooms.list_for_lobby(lobby_id):
        _prune_stale_room_members(context, room.room_id)


def _prune_stale_room_members(context: HandlerContext, room_id: int) -> None:
    """Remove room members whose session state no longer points to this room."""

    room = context.rooms.get(room_id)
    if room is None:
        return

    for member_session_id in tuple(room.members):
        member_session = context.sessions.get(member_session_id)
        if member_session is None or member_session.room_id == 0:
            context.rooms.leave(room_id, member_session_id)


def _normalize_room_password(value: str) -> str:
    """Map known client sentinel text to an empty room password."""

    if value.casefold() in {sentinel.casefold() for sentinel in ROOM_PASSWORD_EMPTY_SENTINELS}:
        return ''
    return value


def _build_chat_echo_payload(payload: bytes) -> bytes:
    """Mirror the original client chat payload unchanged.

    Payload layout:
    - `u8 username_len`
    - `u8 team_len`
    - `username_len` bytes of username
    - `team_len` bytes of team
    - `len(payload) - 2 - username_len - team_len` bytes of message text

    Auto Modellista already sends the full chat record, so the server should
    relay those bytes unchanged instead of rebuilding the structure.
    """

    return payload


def _broadcast_lobby_chat(
    context: HandlerContext,
    lobby_id: int,
    payload: bytes,
    type_flags: int,
    exclude_session_id: int | None = None,
    exclude_room_ids: Collection[int] = (),
) -> list[SnapMessage]:
    """Create one lobby chat callback packet per lobby member.

    Members keep their lobby while in a room. Those in a started race are left
    out: race loading (`create_car_common` 0x001ca520) reuses the memory of the
    chat log that `kkTextChatCallBack` (0x002a0a20) would still append to.
    """

    if lobby_id <= 0:
        return []

    messages: list[SnapMessage] = []
    for member in context.sessions.list_lobby_members(lobby_id):
        if exclude_session_id is not None and member.session_id == exclude_session_id:
            continue
        if member.room_id in exclude_room_ids:
            continue
        messages.append(
            context.direct(
                endpoint=member.endpoint,
                session_id=member.session_id,
                type_flags=type_flags,
                command=commands.CMD_SEND,
                payload=payload,
                acknowledge_number=ack_for_session(member),
            )
        )
    return messages


def _broadcast_room_chat(
    context: HandlerContext,
    room_id: int,
    payload: bytes,
    type_flags: int,
    exclude_session_id: int | None = None,
) -> list[SnapMessage]:
    """Create one room chat callback packet per room member."""

    if room_id <= 0:
        return []

    messages: list[SnapMessage] = []
    for member in context.sessions.list_room_members(room_id):
        if exclude_session_id is not None and member.session_id == exclude_session_id:
            continue
        messages.append(
            context.direct(
                endpoint=member.endpoint,
                session_id=member.session_id,
                type_flags=type_flags,
                command=commands.CMD_SEND,
                payload=payload,
                acknowledge_number=ack_for_session(member),
            )
        )
    return messages


def _broadcast_room_game_packet(
    *,
    context: HandlerContext,
    request: SnapMessage,
    room_id: int,
    payload: bytes,
    exclude_session_id: int | None,
    type_flags: int | None = None,
) -> list[SnapMessage]:
    """Relay game packet to other room members."""

    if room_id <= 0:
        return []

    outbound_type_flags = request.type_flags if type_flags is None else type_flags

    messages: list[SnapMessage] = []
    for member in context.sessions.list_room_members(room_id):
        if exclude_session_id is not None and member.session_id == exclude_session_id:
            continue

        messages.append(
            context.direct(
                endpoint=member.endpoint,
                session_id=member.session_id,
                type_flags=outbound_type_flags,
                command=commands.CMD_SEND,
                payload=payload,
                packet_number=request.packet_number,
                acknowledge_number=ack_for_session(member),
            )
        )
    return messages

def _build_room_join_callbacks(
    *,
    context: HandlerContext,
    joining_session: Session,
    recipients: list[Session],
    type_flags: int,
) -> list[SnapMessage]:
    """Notify existing room members that a player joined."""

    account = context.accounts.get_by_id(joining_session.user_id)
    team = '' if account is None else account.team
    payload = struct.pack(
        '>16s2L16s',
        pack_fixed(joining_session.username, 16),
        joining_session.session_id,
        0,
        pack_fixed(team, 16),
    )

    messages: list[SnapMessage] = []
    for member in recipients:
        if member.session_id == joining_session.session_id:
            continue
        messages.append(
            context.direct(
                endpoint=member.endpoint,
                session_id=member.session_id,
                type_flags=type_flags,
                command=commands.CMD_JOIN,
                payload=payload,
                acknowledge_number=ack_for_session(member),
            )
        )
    return messages
