import pytest

from vv.errors import Code, VVError
from vv.mcp_provider import cart_response_link, valid_link

MOBILE = "https://vkusvill.ru/mobile?basket&share=80337"
LEGACY = "https://vkusvill.ru/?share_basket=0123456789"


@pytest.mark.parametrize(
    "value",
    [
        MOBILE,
        LEGACY,
        "https://www.vkusvill.ru?share_basket=123",
        "https://www.vkusvill.ru/mobile/?basket&share=test-ID_123",
    ],
)
def test_cart_links_preserved(value):
    assert valid_link(value) == value
    for data in (
        dict(link=value),
        dict(url=value),
        dict(link=None, url=value),
        dict(link=value, url=value),
    ):
        assert cart_response_link(data) == value


@pytest.mark.parametrize(
    "value",
    [
        MOBILE + "#",
        MOBILE + "#fragment",
        MOBILE + "&redirect=https://elsewhere.invalid",
        MOBILE + "&share=9",
        MOBILE + "&basket",
        MOBILE + "&",
        MOBILE + "%0a",
        MOBILE + "\n",
        MOBILE + "?",
        MOBILE + "/x",
        MOBILE + " " * 10,
        MOBILE + "x" * 2000,
        MOBILE.replace("basket&", ""),
        MOBILE.replace("basket&", "basket=1&"),
        MOBILE.replace("80337", ""),
        MOBILE.replace("80337", "%2F"),
        MOBILE.replace("vkusvill.ru", "vkusvill.ru.invalid"),
        MOBILE.replace("https:", "http:"),
        MOBILE.replace("vkusvill.ru", "user@vkusvill.ru"),
        MOBILE.replace("ru/", "ru:443/"),
        MOBILE.replace("ru/", "ru\\/"),
        MOBILE.replace("ru/", "ru/../"),
        MOBILE.replace("vill", "vi\tll"),
        MOBILE.replace("vkusvill.ru", "[invalid"),
        LEGACY + "&share_basket=",
        LEGACY + "&other=",
        LEGACY.replace("0123456789", "１２"),
        None,
        [],
        {},
        1,
    ],
)
def test_reject_ambiguous_or_untrusted_cart(value):
    with pytest.raises(VVError) as exc:
        valid_link(value)
    assert exc.value.code == Code.SCHEMA_CHANGED
    with pytest.raises(VVError) as exc:
        cart_response_link({"link": value})
    assert exc.value.code == Code.OUTCOME_UNKNOWN
    assert not exc.value.retryable
    assert "80337" not in exc.value.message


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"link": LEGACY, "url": MOBILE},
        {"link": "bad", "url": MOBILE},
        {"link": MOBILE, "url": "bad"},
        {"link": "", "url": MOBILE},
    ],
)
def test_ambiguous_response_has_no_fallback(data):
    with pytest.raises(VVError) as exc:
        cart_response_link(data)
    assert exc.value.code == Code.OUTCOME_UNKNOWN
    assert "80337" not in exc.value.message
