"""7TV emote parsing, against the shape of the live `/v3/emote-sets/global` response."""

from __future__ import annotations

from typing import Any

from livestream_list.chat.emotes.provider import SevenTVProvider


def _file(scale: int, frames: int) -> dict[str, Any]:
    static = f"{scale}x_static.webp" if frames > 1 else f"{scale}x.webp"
    return {
        "name": f"{scale}x.webp",
        "static_name": static,
        "width": 32 * scale,
        "height": 32 * scale,
        "frame_count": frames,
        "size": 13620,
        "format": "WEBP",
    }


def _active_emote(
    emote_id: str, name: str, *, outer_flags: int, inner_flags: int, frames: int
) -> dict[str, Any]:
    return {
        "id": emote_id,
        "name": name,
        "flags": outer_flags,
        "timestamp": 1628806809000,
        "data": {
            "id": emote_id,
            "name": name,
            "flags": inner_flags,
            "lifecycle": 3,
            "listed": True,
            "animated": frames > 1,
            "host": {
                "url": f"//cdn.7tv.app/emote/{emote_id}",
                "files": [_file(1, frames), _file(2, frames)],
            },
        },
    }


# Recorded 2026-11-28 and trimmed to four of the 45 emotes. RainTime and PETPET
# are overlays: the set entry carries flags=1 and the emote itself flags=256.
GLOBAL_SET: dict[str, Any] = {
    "id": "01HKQT8EWR000ESSWF3625XCS4",
    "name": "Global Emotes",
    "flags": 0,
    "tags": [],
    "immutable": False,
    "privileged": False,
    "emote_count": 45,
    "capacity": 1000,
    "emotes": [
        _active_emote(
            "01FCY771D800007PQ2DF3GDTN6", "RainTime", outer_flags=1, inner_flags=256, frames=15
        ),
        _active_emote(
            "01FE3XY508000AA32JP519W2EW", "PETPET", outer_flags=1, inner_flags=256, frames=5
        ),
        _active_emote("01GGD5PJA8000FH13S498E9D8X", "ppL", outer_flags=0, inner_flags=0, frames=1),
        _active_emote(
            "01GB2TN09G000AZXHZ8HNEZX6G", "Clap2", outer_flags=0, inner_flags=0, frames=2
        ),
    ],
}


def _parse_all(payload: dict[str, Any]) -> dict[str, Any]:
    provider = SevenTVProvider()
    parsed = [provider._parse_emote(entry) for entry in payload["emotes"]]
    return {emote.name: emote for emote in parsed if emote}


def test_overlay_emotes_in_the_global_set_are_zero_width() -> None:
    emotes = _parse_all(GLOBAL_SET)

    assert set(emotes) == {"RainTime", "PETPET", "ppL", "Clap2"}
    assert emotes["RainTime"].zero_width
    assert emotes["PETPET"].zero_width
    assert not emotes["ppL"].zero_width
    assert not emotes["Clap2"].zero_width


def test_parsed_emote_keeps_its_id_and_cdn_url() -> None:
    emote = _parse_all(GLOBAL_SET)["RainTime"]

    assert emote.id == "01FCY771D800007PQ2DF3GDTN6"
    assert emote.provider == "7tv"
    assert emote.url_template == "https://cdn.7tv.app/emote/01FCY771D800007PQ2DF3GDTN6/2x.webp"


def test_zero_width_is_read_from_either_flag() -> None:
    provider = SevenTVProvider()

    # The set can mark an emote as an overlay that its author did not.
    set_only = provider._parse_emote(
        _active_emote("a1", "SetOnly", outer_flags=1, inner_flags=0, frames=1)
    )
    emote_only = provider._parse_emote(
        _active_emote("a2", "EmoteOnly", outer_flags=0, inner_flags=256, frames=1)
    )

    assert set_only is not None and set_only.zero_width
    assert emote_only is not None and emote_only.zero_width


def test_private_flag_is_not_mistaken_for_zero_width() -> None:
    # Bit 0 of the emote's own flags means "private". It was being read as
    # zero-width, while the real zero-width bit (256) was ignored.
    provider = SevenTVProvider()
    private = provider._parse_emote(
        _active_emote("a3", "Private", outer_flags=0, inner_flags=1, frames=1)
    )

    assert private is not None and not private.zero_width


def test_malformed_flags_do_not_drop_the_emote() -> None:
    entry = _active_emote("a5", "NullFlags", outer_flags=0, inner_flags=0, frames=1)
    entry["flags"] = None
    entry["data"]["flags"] = None

    emote = SevenTVProvider()._parse_emote(entry)

    assert emote is not None and not emote.zero_width
