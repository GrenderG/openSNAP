"""Auto Modellista beta1 game plugin."""

import logging
import struct

from opensnap.core.context import HandlerContext
from opensnap.core.sessions import Session
from opensnap.plugins.automodellista import AutoModellistaPlugin
from opensnap.plugins.automodellista.plugin import (
    _is_allowed_lobby_id,
    _prune_stale_room_members,
)
from opensnap.plugins.base import SnapTitle
from opensnap.plugins.common import USER_ATTRIBUTE_TOKEN
from opensnap.protocol import commands
from opensnap.protocol.codec import (
    PacketDecodeError,
    decode_datagram as decode_snap_datagram,
    encode_messages as encode_snap_messages,
)
from opensnap.protocol.constants import (
    FLAG_CHANNEL_BITS,
    FLAG_MULTI,
    FLAG_RELIABLE,
    FLAG_RESPONSE,
    FLAG_ROOM,
    FOOTER_MARKER_KAGE,
    TYPE_LOBBY_RELAY,
    TYPE_ROOM_RELAY,
)
from opensnap.protocol.fields import get_len_prefixed_string, get_u16, get_u32
from opensnap.protocol.models import (
    Endpoint,
    SnapMessage,
    WIRE_FORMAT_AM_BETA1_LEGACY,
    WIRE_FORMAT_SNAP,
)

_LOGGER = logging.getLogger('opensnap.plugins.automodellista_beta1')

LEGACY_ROOM_ENTRY_COMMAND = 0x6406
LEGACY_ROOM_CURRENT_PLAYERS_COMMAND = 0x6403
LEGACY_ROOM_INFO_COMMAND = 0x640B
_LEGACY_HEADER_SIZE = 16
_LEGACY_MARKER = 0x81
_LEGACY_TRAILER = b'\xff\xff\xff'


class AutoModellistaBeta1Plugin(AutoModellistaPlugin):
    """Auto Modellista beta1 behavior layered on top of shared SNAP handlers."""

    name = 'automodellista_beta1'
    # `SLUS_204.98` (`0x0035de34`) shares 0xCAAD with release but builds the
    # legacy footer.
    snap_titles = (SnapTitle(title_code=0xCAAD, footer_marker=FOOTER_MARKER_KAGE, name='Auto Modellista beta1'),)
    # Beta1 stops polling the network from a race's finish until it is back in
    # the lobby (`race_finish_func` 0x001f8694 and `to_net_car_save` 0x001f70d4
    # clear the flag `flmwVSyncCallback` 0x0013dfd0 polls on), so it cannot ACK
    # the room's result transition or relays on the results and car save
    # screens, which the player leaves at their own pace.
    reliable_timeout_seconds = 300.0
    # Room join and leave callbacks (0x003616c0, 0x003618e0) without `0x4000`:
    # its ACK word would re-ACK the member's last packet, and `kkSetRevAck`
    # (0x002ebaa8..0x002ebaf4) then stops resending the member's packets in
    # flight. `0x4000` is stripped before dispatch (0x002e848c), so the
    # callbacks reach the same slots, and the framed link folds a pending
    # ACK into them instead.
    room_callback_flags = FLAG_ROOM | FLAG_RELIABLE
    # Chat without `0x4000` for the same reason. Room chat is also reliable: it
    # carries the host's notice that it closed the room (0x002cbe60), and
    # dispatch picks the chat slot without reading `0x8000` (0x002e7f38).
    lobby_chat_flags = TYPE_LOBBY_RELAY
    room_chat_flags = TYPE_ROOM_RELAY | FLAG_RELIABLE
    # Beta1 merges every datagram waiting at one poll into a single buffer and
    # drops what follows a leading bare ACK (`CopyDataToBuf` 0x002ed400,
    # `kkReceiveExtentCheck` 0x002ec080), and a non-matching ACK stops it
    # resending earlier packets (`kkSetRevAck` 0x002ebaf4; `kkSendOperation`
    # resends state 4 only, 0x002e6b28): one swallowed ACK then fills its
    # 16-slot send window and the game fails with error 601. The SDK's own
    # sender never puts two datagrams in one frame.
    framed_sender = True

    def register_handlers(self, router, context: HandlerContext) -> None:
        super().register_handlers(router, context)
        router.register(LEGACY_ROOM_ENTRY_COMMAND, self._handle_legacy_room_entry)

    def _handle_join(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        room_id = _room_id_from_join_message(message)
        session = context.sessions.get(message.session_id)
        # Room members get a room `USER` count refresh on joins: `SLUS_204.98`
        # `kkDispatchingOperation` (`0x002e7cb0`) hands every room
        # `CMD_QUERY_ATTRIBUTE` reply to callback slot 22 without matching a
        # pending query, and `lbc_in_room_00` registers
        # `BgCallBackGetJoinUserRoom` (`0x0035e270`) there, which stores
        # `lhu +8` of the swapped payload (`kkPAttributeSwap`) as the room count.
        already_member = session is not None and room_id != 0 and session.room_id == room_id
        result = super()._handle_join(context, message)

        if (
            room_id == 0
            or already_member
            or not _produced_peer_membership_callback(result, commands.CMD_JOIN, message.endpoint)
        ):
            return result

        return result + _build_room_user_count_callbacks(
            context=context,
            room_id=room_id,
            excluding_endpoint=message.endpoint,
        )

    def _handle_leave(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        room_id = _room_id_before_leave(context, message)
        result = super()._handle_leave(context, message)

        if room_id == 0 or not _produced_peer_membership_callback(result, commands.CMD_LEAVE, message.endpoint):
            return result

        return result + _build_room_user_count_callbacks(
            context=context,
            room_id=room_id,
            excluding_endpoint=message.endpoint,
        )

    def _handle_room_game_send(
        self,
        *,
        context: HandlerContext,
        session: Session,
        request: SnapMessage,
        type_flags: int | None = None,
    ) -> list[SnapMessage]:
        # Relay a room game packet without the sender's `0x4000`, which only
        # says the sender's packet carries an ACK for the server
        # (`kkSetACKToSendData`). Kept, each relay re-ACKs the recipient's last
        # packet; `kkSetRevAck` (0x002ebaf4) matches no packet in flight, stops
        # resending them all, and a lost ACK then ends in error 601.
        flags = (request.type_flags if type_flags is None else type_flags) & ~FLAG_RESPONSE
        return super()._handle_room_game_send(context=context, session=session, request=request, type_flags=flags)

    def _handle_query_attribute(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        channel_type = message.type_flags & FLAG_CHANNEL_BITS
        if (
            channel_type != FLAG_CHANNEL_BITS
            or (message.type_flags & FLAG_MULTI) == 0
            or len(message.payload) < 8
            or message.payload[4:8] != USER_ATTRIBUTE_TOKEN
        ):
            return super()._handle_query_attribute(context, message)

        lobby_id = get_u32(message.payload, 0)
        users_in_lobby = 0
        if _is_allowed_lobby_id(context, lobby_id):
            users_in_lobby = context.sessions.count_users_in_lobby(lobby_id)

        # Beta1 keeps lobby USER queries on the normal single-reply callback
        # path even when they ride inside one top-level multi datagram.
        return [
            context.reply(
                message,
                type_flags=FLAG_CHANNEL_BITS | FLAG_RESPONSE,
                command=commands.CMD_QUERY_ATTRIBUTE,
                payload=struct.pack('>L4sL', lobby_id, USER_ATTRIBUTE_TOKEN, users_in_lobby),
            )
        ]

    def decode_datagram(self, payload: bytes, endpoint: Endpoint) -> list[SnapMessage]:
        """Decode SNAP datagrams plus the beta1 legacy room-entry packet family."""

        try:
            return decode_snap_datagram(payload, endpoint)
        except PacketDecodeError as snap_exc:
            legacy_message = _decode_legacy_datagram(payload, endpoint)
            if legacy_message is None:
                raise snap_exc
            return [legacy_message]

    def encode_messages(self, messages: list[SnapMessage], *, footer_bytes: bytes | None = None) -> bytes:
        """Encode outbound beta1 messages using the correct wire format."""

        if not messages:
            raise ValueError('At least one message is required.')
        if messages[0].wire_format == WIRE_FORMAT_SNAP:
            return encode_snap_messages(messages, footer_bytes=footer_bytes)
        if len(messages) != 1:
            raise ValueError('Auto Modellista beta1 legacy datagrams must contain exactly one message.')
        return _encode_legacy_datagram(messages[0])

    def _handle_legacy_room_entry(self, context: HandlerContext, message: SnapMessage) -> list[SnapMessage]:
        try:
            room_id = get_u16(message.payload, 0)
            get_len_prefixed_string(message.payload, 2)
        except struct.error:
            _LOGGER.warning(
                'Rejecting Auto Modellista beta1 legacy room-entry from %s:%d: payload is truncated.',
                message.endpoint.host,
                message.endpoint.port,
            )
            return []

        session = context.sessions.get_by_endpoint(message.endpoint)
        if session is None:
            _LOGGER.warning(
                (
                    'Rejecting Auto Modellista beta1 legacy room-entry command '
                    f'for room {room_id}: no session matched {message.endpoint.host}:{message.endpoint.port}.'
                ),
            )
            return []

        _prune_stale_room_members(context, room_id)
        room = context.rooms.get(room_id)
        if room is None:
            _LOGGER.warning(
                'Ignoring Auto Modellista beta1 legacy room-entry for unknown room %d from %s:%d.',
                room_id,
                message.endpoint.host,
                message.endpoint.port,
            )
            return []

        current_players = len(room.members)
        max_players = min(room.max_players, context.config.server.max_players_per_room)
        return [
            SnapMessage(
                endpoint=message.endpoint,
                type_flags=message.type_flags,
                packet_number=0,
                command=LEGACY_ROOM_CURRENT_PLAYERS_COMMAND,
                session_id=0,
                sequence_number=0,
                acknowledge_number=0,
                payload=struct.pack('>2H', room_id, current_players),
                wire_format=WIRE_FORMAT_AM_BETA1_LEGACY,
            ),
            SnapMessage(
                endpoint=message.endpoint,
                type_flags=message.type_flags,
                packet_number=0,
                command=LEGACY_ROOM_INFO_COMMAND,
                session_id=0,
                sequence_number=0,
                acknowledge_number=0,
                payload=struct.pack('>6H', room_id, max_players, 0, 0, 0, 0),
                wire_format=WIRE_FORMAT_AM_BETA1_LEGACY,
            ),
        ]

def _decode_legacy_datagram(payload: bytes, endpoint: Endpoint) -> SnapMessage | None:
    """Decode one beta1 legacy room-entry datagram."""

    if len(payload) < _LEGACY_HEADER_SIZE:
        return None
    if payload[4] != _LEGACY_MARKER or payload[13:16] != _LEGACY_TRAILER:
        return None

    payload_length = struct.unpack_from('>H', payload, 8)[0]
    total_length = _LEGACY_HEADER_SIZE + payload_length
    if len(payload) != total_length:
        raise PacketDecodeError(
            (
                'Auto Modellista beta1 legacy datagram length mismatch: '
                f'header says {payload_length} body byte(s), got {len(payload) - _LEGACY_HEADER_SIZE}.'
            )
        )

    return SnapMessage(
        endpoint=endpoint,
        type_flags=payload[5],
        packet_number=0,
        command=struct.unpack_from('>H', payload, 6)[0],
        session_id=0,
        sequence_number=0,
        acknowledge_number=0,
        payload=payload[_LEGACY_HEADER_SIZE:total_length],
        wire_format=WIRE_FORMAT_AM_BETA1_LEGACY,
    )


def _encode_legacy_datagram(message: SnapMessage) -> bytes:
    """Encode one beta1 legacy room-entry datagram."""

    if message.wire_format != WIRE_FORMAT_AM_BETA1_LEGACY:
        raise ValueError(f'Unsupported Auto Modellista beta1 wire format: {message.wire_format}.')

    header = bytearray(_LEGACY_HEADER_SIZE)
    header[4] = _LEGACY_MARKER
    header[5] = message.type_flags & 0xFF
    struct.pack_into('>H', header, 6, message.command & 0xFFFF)
    struct.pack_into('>H', header, 8, len(message.payload))
    header[13:16] = _LEGACY_TRAILER
    return bytes(header) + message.payload


def _room_id_from_join_message(message: SnapMessage) -> int:
    """Return the requested room id for a normal beta1 room join."""

    if (message.type_flags & FLAG_CHANNEL_BITS) != FLAG_ROOM:
        return 0
    if len(message.payload) < 4:
        return 0
    return get_u32(message.payload, 0)


def _room_id_before_leave(context: HandlerContext, message: SnapMessage) -> int:
    """Return the caller's current room before the shared leave handler clears it."""

    session = context.sessions.get(message.session_id)
    if session is None:
        return 0
    if (message.type_flags & FLAG_CHANNEL_BITS) != FLAG_ROOM:
        return 0
    return session.room_id


def _produced_peer_membership_callback(
    messages: list[SnapMessage],
    command: int,
    requester: Endpoint,
) -> bool:
    """Detect one real membership change callback, not a wrapper-only retry."""

    return any(message.command == command and message.endpoint != requester for message in messages)


def _build_room_user_count_callbacks(
    *,
    context: HandlerContext,
    room_id: int,
    excluding_endpoint: Endpoint,
) -> list[SnapMessage]:
    """Push the beta1 room USER count callback to existing room members.

    Without `0x4000`, like the join and leave callbacks it follows (see
    `room_callback_flags`).
    """

    room = context.rooms.get(room_id)
    if room is None:
        return []

    payload = struct.pack('>L4sL', room_id, USER_ATTRIBUTE_TOKEN, len(room.members))
    messages: list[SnapMessage] = []
    for member in context.sessions.list_room_members(room_id):
        if member.endpoint == excluding_endpoint:
            continue
        messages.append(
            context.direct(
                endpoint=member.endpoint,
                session_id=member.session_id,
                type_flags=FLAG_ROOM,
                command=commands.CMD_QUERY_ATTRIBUTE,
                payload=payload,
            )
        )
    return messages
