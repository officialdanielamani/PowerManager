from app.services import devconfig


def test_keep_session_after_update_goes_to_the_meter():
    doc = devconfig._sess_doc({"sess_mode": "duration", "dur_min": 60, "auto": True, "keep": True})
    assert doc["keep"] is True and doc["auto"] is True
    assert devconfig._sess_doc({"sess_mode": "none"})["keep"] is False
