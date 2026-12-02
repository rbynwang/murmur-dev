"""The node record over many runs (node/record.py): memory holds its latest rows, what people said and what a restart reads back of the run now on;
the file is cut down to the same at a new run. A looping replay must not grow either without end, and must not forget what a restart counts on."""
from __future__ import annotations

import json

from murmur.node import record

TS = "2025-01-27 17:00"


def fill(log: record.Log, n: int, kind: str = "tool") -> list[dict]:
    """n more rows of a kind no restart reads back, as a node writes them."""
    return [log.add(kind, ts=TS, i=i) for i in range(n)]


def lines(path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_memory_holds_the_latest_500_rows_and_the_numbers_and_the_chain_go_on_through_the_rows_that_left():
    log = record.Log("home-01")
    written = fill(log, 620)
    assert record.MAX_ROWS == 500 and len(log.rows) == 500 and log.total == 620
    assert [r["n"] for r in written] == list(range(1, 621)) and log.rows == written[120:]          # the oldest 120 have left memory
    assert log.places == [r["n"] for r in log.rows] and log.window() == (log.places, log.rows)
    assert all(b["prev"] == a["hash"] for a, b in zip(written, written[1:])) and log.last_hash == written[-1]["hash"]
    assert [r["i"] for r in log.all("tool")] == list(range(120, 620)) and log.all("step") == []


def test_what_people_said_stays_when_the_rows_around_it_have_left_and_only_its_latest_200_rows_are_held():
    log = record.Log("home-01")
    log.add("owner_seq", seq={"k1": 1})
    said = log.add("owner_channel", role="owner", verb="close_group", group="car", seq=1, result={"status": "done"})
    fill(log, 700)
    assert not any(r["kind"] in record.CHANNEL_KINDS for r in log.rows)                            # neither is among the latest rows now
    assert [r["seq"] for r in log.all("owner_seq")] == [{"k1": 1}] and log.all("owner_channel") == [said]
    assert [r["n"] for r in log.restart_rows()][:3] == [1, 2, 203] and len(log.restart_rows()) == 502      # a restart reads them first, then the latest rows
    for i in range(2, 207):
        log.add("owner_seq", seq={"k1": i})
    assert record.CHANNEL_ROWS == 200 and [r["seq"]["k1"] for r in log.all("owner_seq")] == list(range(7, 207)) and log.all("owner_channel") == []


def test_a_restart_in_a_long_run_still_knows_every_call_that_ran_and_the_alarm_and_runs_none_of_them_again(tmp_path):
    path = tmp_path / "decisions" / "home-01.jsonl"
    log = record.Log("home-01", path)
    steps = record.Steps(log)
    assert steps.once("last run's call", lambda: {"status": "done", "run": 0}) == {"status": "done", "run": 0}
    steps.new_run()
    assert steps.once("call-1", lambda: {"status": "done", "kw": 3.3}) == {"status": "done", "kw": 3.3}
    steps.once("call-2", lambda: {"status": "partly"}, final=lambda out: False)                      # nothing happened: it may be tried again
    log.add("alarm", why="the guard stopped a call")
    log.add("request", request={"id": "req-1"})
    fill(log, 900, "model")                                                                          # a long run: all of that has left the latest rows
    assert len(log.rows) == 500 and {r["kind"] for r in log.rows} == {"model"}

    back = record.Log("home-01", path)                                                               # the node starts again and reads its file
    assert (back.total, back.last_hash, back.rows, back.places) == (log.total, log.last_hash, log.rows, log.places)
    again = record.Steps(back)
    assert again.done == {"call-1": {"status": "done", "kw": 3.3}}                                   # the last run's call is not this run's
    ran = []
    assert again.once("call-1", lambda: ran.append(1)) == {"status": "done", "kw": 3.3} and ran == []
    assert again.once("call-2", lambda: ran.append(2) or {"status": "done"}) == {"status": "done"} and ran == [2]
    kept = [(r["kind"], r.get("why") or (r.get("request") or {}).get("id")) for r in back.restart_rows() if r["kind"] in ("alarm", "request")]
    assert kept == [("alarm", "the guard stopped a call"), ("request", "req-1")]
    assert [r["n"] for r in back.restart_rows()] == sorted(r["n"] for r in back.restart_rows())      # in the log's order


def test_a_file_under_its_size_is_left_alone_and_one_over_it_is_cut_down_at_a_new_run_to_what_a_restart_reads(tmp_path, monkeypatch):
    path = tmp_path / "home-01.jsonl"
    log = record.Log("home-01", path)
    steps = record.Steps(log)
    said = log.add("owner_seq", seq={"k1": 4})
    steps.new_run()
    steps.once("call-1", lambda: {"status": "done"})
    fill(log, 300)
    before = path.read_bytes()
    assert record.MAX_FILE_BYTES == 8_000_000 and record.TAIL_ROWS == 100 and log.compact_if_needed() is False and path.read_bytes() == before
    assert record.Log("home-01").compact_if_needed(0) is False                                       # a log with no file has nothing to cut

    monkeypatch.setattr(record, "MAX_FILE_BYTES", 2_000)
    steps.new_run()                                                                                  # the file is over its size: cut down, then the new run's row
    rows = lines(path)
    assert [r["n"] for r in rows] == [1, 2, 3, 4, *range(205, 306)] and not path.with_name(path.name + ".tmp").exists()
    assert [r["kind"] for r in rows[:4]] == ["owner_seq", "new_run", "started", "finished"] and rows[-1]["kind"] == "new_run"
    assert rows == [r for r in log.restart_rows() if r["n"] < 5] + log.rows[-101:] and len(path.read_bytes()) < len(before) / 2
    assert log.total == 305 and len(log.rows) == 305 and steps.done == {}                            # memory is as it was: only the file is cut

    with path.open("ab") as f:
        f.write(b'{"n":306,"kind":"tool","node":"home-01","ts":"2025-')                              # a power cut in the middle of the next row
    back = record.Log("home-01", path)
    assert path.with_name(path.name + ".torn").read_bytes() == b'{"n":306,"kind":"tool","node":"home-01","ts":"2025-\n' and lines(path) == rows
    assert (back.total, back.last_hash) == (305, rows[-1]["hash"]) and back.places == [r["n"] for r in rows] and back.all("owner_seq") == [said]
    assert record.Steps(back).done == {}                                                             # the new run starts clean
    row = back.add("step", step="1 offer", ts=TS, state="entered")
    assert (row["n"], row["prev"]) == (306, rows[-1]["hash"]) and lines(path)[-1] == row             # the numbers and the chain go on


def test_a_file_cut_down_in_the_middle_of_a_run_still_brings_the_run_back(tmp_path):
    path = tmp_path / "home-01.jsonl"
    log = record.Log("home-01", path)
    steps = record.Steps(log)
    steps.new_run()
    steps.once("call-1", lambda: {"status": "done"})
    log.add("alarm", why="stop")
    fill(log, 400, "model")
    assert log.compact_if_needed(max_bytes=0) is True                                                # as a power cut would leave it: cut down, the new run's row not yet written
    assert [r["n"] for r in lines(path)] == [1, 2, 3, 4, *range(305, 405)]
    back = record.Log("home-01", path)
    assert record.Steps(back).done == {"call-1": {"status": "done"}} and [r["why"] for r in back.restart_rows() if r["kind"] == "alarm"] == ["stop"]
    assert back.total == 404 and back.add("tool", ts=TS)["n"] == 405
