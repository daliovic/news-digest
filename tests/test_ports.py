"""news_digest/ports.py: port suggestions. The probe is a fake, so no port is bound."""

from news_digest.ports import OLD_APP_PORT, busy_hint, suggest_port


def test_suggest_skips_the_old_app_port():
    assert OLD_APP_PORT == 8765
    assert suggest_port(8764, lambda p: True) == 8766


def test_suggest_skips_ports_in_avoid():
    assert suggest_port(18000, lambda p: True, avoid=(18001,)) == 18002


def test_suggest_skips_busy_ports_and_gives_up():
    assert suggest_port(18000, lambda p: p == 18003) == 18003
    assert suggest_port(18000, lambda p: False) is None


def test_hint_without_a_free_port_names_none():
    assert busy_hint("port", 18000, lambda p: False) == "port 18000 ([server] port) is in use on 127.0.0.1"
