"""TG_PROXY for the userbot (tguserbot/userbot.py): where the network blocks Telegram's data centres, the client goes
through an HTTP(S) or SOCKS proxy or an MTProxy. Only the arguments are checked here; nothing connects."""

import pytest
from telethon.network.connection import ConnectionTcpMTProxyRandomizedIntermediate

from catix.tguserbot.userbot import ConnectionHttpsProxy, proxy_args


def test_no_proxy_gives_no_arguments():
    assert proxy_args(None) == {} and proxy_args("") == {}


def test_socks5_and_http_proxies_with_a_password():
    args = proxy_args("socks5://bot:p%40ss@10.0.0.5:1080")
    assert args["proxy"] == {"proxy_type": "socks5", "addr": "10.0.0.5", "port": 1080, "rdns": True, "username": "bot", "password": "p@ss"}
    args = proxy_args("http://bot:secret@proxy.example:3128")
    assert args["proxy"] == {"proxy_type": "http", "addr": "proxy.example", "port": 3128, "rdns": True, "username": "bot", "password": "secret"}


def test_an_https_proxy_with_a_password():
    args = proxy_args("https://bot:p%40ss@proxy.example:8443")
    assert args == {"connection": ConnectionHttpsProxy,
                    "proxy": {"addr": "proxy.example", "port": 8443, "username": "bot", "password": "p@ss"}}


def test_an_mtproxy():
    args = proxy_args("mtproxy://dd0123456789abcdef0123456789abcdef@proxy.example:443")
    assert args == {"connection": ConnectionTcpMTProxyRandomizedIntermediate,
                    "proxy": ("proxy.example", 443, "dd0123456789abcdef0123456789abcdef")}


def test_a_malformed_proxy_is_refused():
    with pytest.raises(ValueError):
        proxy_args("socks5://host-without-port")
