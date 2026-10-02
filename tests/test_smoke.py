from app.services.tracking import normalize_referrer, parse_device_browser


def test_normalize_referrer():
    assert normalize_referrer(None) == "Direct"
    assert normalize_referrer("https://www.instagram.com/p/x") == "instagram.com"


def test_parse_device_browser_unknown():
    assert parse_device_browser(None) == ("unknown", "Other")
