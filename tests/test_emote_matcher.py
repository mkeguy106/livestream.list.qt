import time
from dataclasses import dataclass

from livestream_list.chat.emotes.matcher import find_third_party_emotes


@dataclass
class ChatEmote:
    id: str
    name: str
    url_template: str
    provider: str


def _emote(name: str) -> ChatEmote:
    return ChatEmote(id=name.lower(), name=name, url_template="http://example", provider="7tv")


def _positions(text: str, emote_names: list[str], claimed=None):
    emote_map = {name: _emote(name) for name in emote_names}
    matches = find_third_party_emotes(text, emote_map, claimed)
    return [(start, end, emote.name) for start, end, emote in matches]


def test_match_simple_word():
    text = "hello Kappa world"
    assert _positions(text, ["Kappa"]) == [(6, 11, "Kappa")]


def test_match_punct_wrapped():
    text = "(Kappa)!"
    assert _positions(text, ["Kappa"]) == [(1, 6, "Kappa")]


def test_match_brackets():
    text = "[Kappa]"
    assert _positions(text, ["Kappa"]) == [(1, 6, "Kappa")]


def test_match_combined_punct():
    text = "D:"
    assert _positions(text, ["D:"]) == [(0, 2, "D:")]


def test_skip_url():
    text = "https://example.com/Kappa"
    assert _positions(text, ["Kappa"]) == []


def test_no_overlap():
    text = "Kappa"
    assert _positions(text, ["Kappa"], claimed=[(0, 5)]) == []


def test_multiple_in_single_token():
    text = "Kappa,Kappa"
    assert _positions(text, ["Kappa"]) == [(0, 5, "Kappa"), (6, 11, "Kappa")]


# --- text that only looks like an emote --------------------------------------


def test_mention_is_not_an_emote():
    # "@forsen hi" used to render the emote "forsen" after the @.
    assert _positions("@forsen hi", ["forsen"]) == []
    assert _positions("hey @forsen, forsen", ["forsen"]) == [(13, 19, "forsen")]


def test_bare_www_link_is_skipped():
    assert _positions("www.twitch.tv/OK", ["OK"]) == []
    assert _positions("(WWW.twitch.tv/OK)", ["OK"]) == []
    assert _positions("see www.twitch.tv/OK OK", ["OK"]) == [(21, 23, "OK")]


def test_any_scheme_link_is_skipped():
    assert _positions("ftp://x/Kappa", ["Kappa"]) == []
    assert _positions("see:https://x.tv/Kappa", ["Kappa"]) == []


def test_word_ending_in_www_is_not_a_link():
    assert _positions("awww. Kappa", ["Kappa"]) == [(6, 11, "Kappa")]


def test_contraction_suffix_is_not_an_emote():
    # The guard already protected "it" in "it's"; the "s" after it was still
    # matched against a one-letter emote.
    assert _positions("it's", ["s", "it"]) == []
    assert _positions("that’s what", ["s", "t"]) == []
    assert _positions("rock'n'roll", ["rock", "n", "roll"]) == []


def test_quoted_emote_still_matches():
    assert _positions("'Kappa'", ["Kappa"]) == [(1, 6, "Kappa")]
    assert _positions("s is 's'", ["s"]) == [(0, 1, "s"), (6, 7, "s")]


def test_punctuation_emote_inside_brackets_still_matches():
    assert _positions('(":)")', [":)"]) == [(2, 4, ":)")]


def test_long_bracket_run_is_cheap():
    # Every left/right trim pair used to be tried, each with its own slice:
    # 17 ms on the GUI thread for a 500-character message, and far worse here.
    text = "(" * 1999 + "!" + ")" * 2000
    emote_names = [f"emote{i}" for i in range(3000)]
    emote_map = {name: _emote(name) for name in emote_names}

    started = time.perf_counter()
    assert find_third_party_emotes(text, emote_map) == []
    assert time.perf_counter() - started < 0.25
