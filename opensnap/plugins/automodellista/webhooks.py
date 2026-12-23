"""Auto Modellista announcements (release and Beta1)."""

from collections.abc import Sequence

from opensnap.webhooks import GameWebhooks


class AutoModellistaWebhooks(GameWebhooks):
    def room_created(self, player: str, room: str) -> None:
        self.emit('room_created', f'>>> **{player}** created room **{room}**.', player=player, room=room)

    def room_joined(self, player: str, room: str) -> None:
        self.emit('room_joined', f'>>> **{player}** joined room **{room}**.', player=player, room=room)

    def room_left(self, player: str, room: str) -> None:
        self.emit('room_left', f'>>> **{player}** left room **{room}**.', player=player, room=room)

    def race_started(self, room: str, players: Sequence[str]) -> None:
        self.emit(
            'race_started',
            f'>>> **{", ".join(players)}** started a race in room **{room}**.',
            room=room,
            players=list(players),
        )

    def course_record(self, player: str, team: str, course: str, lap_ms: int) -> None:
        """Announce a new best lap on one ranking board, given its course name."""

        minutes, rest = divmod(lap_ms, 60_000)
        lap = f'{minutes}\'{rest // 1000:02d}"{rest % 1000:03d}'
        driver = f'**{player}** [{team}]' if team else f'**{player}**'
        self.emit(
            'course_record',
            f'>>> New course record on **{course}**: {driver} with **{lap}**!',
            player=player,
            team=team,
            course=course,
            lap_ms=lap_ms,
        )
