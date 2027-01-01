from bridge.calls import MAX_TEXT, CallLog, format_duration

ALL = {"voice", "fax"}


def nothing():
    pass


def test_duration():
    assert [format_duration(s) for s in (0, 59.9, 61, 3600, 36061)] == [
        "0:00", "0:59", "1:01", "1:00:00", "10:01:01"]


def test_history_survives_a_restart(tmp_path):
    path = tmp_path / "history.json"
    log = CallLog(str(path), 3)
    for number in "12345":
        call = log.start("voice", number, False, nothing)
        call.answer()
        log.end(call)
        log.end(call)  # a second time changes nothing
    running = log.start("fax", "9", True, nothing)
    text = log.history_text(25, ALL)
    assert text.count("\n") == 3 and "from 5" in text and "from 2" not in text

    again = CallLog(str(path), 3)
    assert again.history_text(25, ALL) == text
    assert again.current_text(ALL) == "There are no calls."
    assert again.start("voice", "1", True, nothing).id == running.id


def test_broken_or_unwritable_file(tmp_path, caplog):
    path = tmp_path / "history.json"
    for content in ("{", "[1]", '[{"id": 1}]', "null"):
        path.write_text(content)
        log = CallLog(str(path))
        log.end(log.start("voice", "1", True, nothing))
        assert "to 1" in log.history_text(5, ALL)
    log = CallLog(str(tmp_path / "missing" / "history.json"))
    log.end(log.start("voice", "1", True, nothing))
    assert "Could not save" in caplog.text


def test_history_can_be_off(tmp_path):
    log = CallLog(str(tmp_path / "h.json"), 0)
    log.end(log.start("voice", "1", True, nothing))
    assert log.history_text(5, ALL) == "There are no earlier calls."
    assert not list(tmp_path.iterdir())


def test_long_lists_fit_in_a_message():
    log = CallLog()
    for _ in range(40):
        log.start("voice", "_" * 64, True, nothing)
    assert len(log.current_text(ALL)) <= MAX_TEXT
