"""Work from home: the app log, and sessions that end when capture is lost.

- The desktop app reports what happened on the computer; the server adds the
  punches and automatic punch-outs; only an administrator can read the log.
- A setting turned off, or a screen the app cannot see, ends the session at
  the last moment the screen was visible.
- No screenshot for two intervals plus a few minutes ends the session even
  while the app keeps checking in — except for time with the screen locked.
- Switching somebody to work from home while punched in ends that session at
  the switch, not at its start.
- Idle: the app reporting no keyboard or mouse use ends the session at the
  last use; the server does the same from the activity minutes the app sends,
  after seven minutes. The employee is told only that they were punched out.
"""

from datetime import datetime, timedelta

import pytest

from app.core.datetime import date_key, org_today, utc_now
from app.db.mongo import Collections
from tests.conftest import OFFICE_LOCATION, authed_client, invite_and_accept
from tests.test_screenshots import _employee, _punched_in_from_home, _upload

pytestmark = pytest.mark.usefixtures("db", "_storage_in_tmp")

MAC_APP = {
    "X-Client": "desktop",
    "X-App-Version": "1.0.1",
    "X-App-Platform": "darwin-arm64",
    "X-OS-Version": "26.2.0",
}


@pytest.fixture
def _storage_in_tmp(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.utils.storage import reset_storage_cache

    monkeypatch.setattr(settings, "STORAGE_PROVIDER", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path / "uploads"))
    reset_storage_cache()
    yield
    reset_storage_cache()


async def _log(admin_client, api_prefix, user_id):
    response = await admin_client.get(
        f"{api_prefix}/activity/log", params={"user_id": user_id, "date": str(org_today())}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _clock(at: datetime) -> str:
    from app.core.datetime import to_org_tz

    return f"{to_org_tz(at):%H:%M}"


def _minute(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def _row(minute: datetime, **figures) -> dict:
    """One activity minute as app 1.0.2 sends it: nothing used unless given."""
    return {"minute": minute.isoformat(), "active_seconds": 0, "unseen_seconds": 0, **figures}


APP_102 = {**MAC_APP, "X-App-Version": "1.0.2"}


async def _move_session_start(db, user_id, at):
    await db[Collections.ATTENDANCE].update_one(
        {"user_id": user_id}, {"$set": {"sessions.0.punch_in.at": at}}
    )


async def test_the_app_log_is_written_by_the_app_and_read_only_by_admins(
    admin_client, api_prefix
):
    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "log@example.com")
    client.headers.update(MAC_APP)
    try:
        now = utc_now()
        sent = await client.post(
            f"{api_prefix}/activity/events",
            json={
                "events": [
                    {"at": now.isoformat(), "kind": "APP_OPENED"},
                    {
                        "at": now.isoformat(),
                        "kind": "SETTING_CHANGED",
                        "details": {"setting": "screen", "state": "denied", "first": False},
                    },
                    {
                        "at": now.isoformat(),
                        "kind": "SCREEN_NOT_VISIBLE",
                        "details": {"seconds": 60, "reported": "on"},
                    },
                    # The server's own kinds are not the app's to claim.
                    {"at": now.isoformat(), "kind": "AUTO_PUNCHED_OUT"},
                    # Nor the future.
                    {"at": (now + timedelta(hours=1)).isoformat(), "kind": "APP_CLOSED"},
                ]
            },
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["data"] == {"accepted": 3, "ignored": 2}

        # The employee cannot read it back.
        own = await client.get(f"{api_prefix}/activity/log", params={"user_id": user_id})
        assert own.status_code == 403
    finally:
        await client.aclose()

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    assert "Punched in (website)" in messages
    assert "App opened — 1.0.1, macOS 26.2.0" in messages
    assert "Screen & System Audio Recording: turned off" in messages
    assert (
        "Screen could not be seen for 1 min — macOS reports Screen & System Audio Recording: ON"
        in messages
    )


async def test_a_setting_turned_off_ends_the_session_when_the_screen_was_last_seen(
    admin_client, api_prefix, db
):
    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "off@example.com")
    client.headers.update(MAC_APP)
    started = utc_now() - timedelta(hours=1)
    await _move_session_start(db, user_id, started)
    last_seen = utc_now() - timedelta(minutes=2)
    try:
        stopped = await client.post(
            f"{api_prefix}/screenshots/stopped",
            json={"reason": "SETTING_OFF", "setting": "screen", "at": last_seen.isoformat()},
        )
        assert stopped.status_code == 200, stopped.text
        [session] = stopped.json()["data"]["sessions"]
        assert session["closed_reason"] == "SCREEN_SHARE_STOPPED"
        assert session["closed_detail"] == "SETTING_OFF"
    finally:
        await client.aclose()

    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    ended = record["sessions"][0]
    assert ended["closed_detail"] == "SETTING_OFF"
    assert abs((ended["punch_out"]["at"] - last_seen).total_seconds()) < 1

    notice = await db[Collections.NOTIFICATIONS].find_one({"user_id": user_id})
    assert notice["title"] == "You were punched out"
    assert "Please allow the setting and punch in again." in notice["body"]
    # Nothing about why, for the employee.
    assert "screen" not in notice["body"].lower()

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    # Logged when it happened (now), saying where the session ended (2 min ago).
    [auto] = [m for m in messages if m.startswith("Punched out automatically")]
    assert auto.startswith("Punched out automatically — a setting was turned off (session ended ")


async def test_idle_reported_by_the_app_ends_the_session_at_the_last_use(
    admin_client, api_prefix, db
):
    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "idle@example.com")
    client.headers.update(MAC_APP)
    await _move_session_start(db, user_id, utc_now() - timedelta(hours=1))
    last_use = utc_now() - timedelta(minutes=10, seconds=5)
    try:
        stopped = await client.post(
            f"{api_prefix}/screenshots/stopped",
            json={"reason": "IDLE", "at": last_use.isoformat()},
        )
        assert stopped.status_code == 200, stopped.text
        [session] = stopped.json()["data"]["sessions"]
        assert session["closed_detail"] == "IDLE"
        # The ten idle minutes are not worked.
        assert session["duration_minutes"] == 49
    finally:
        await client.aclose()

    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    assert abs((record["sessions"][0]["punch_out"]["at"] - last_use).total_seconds()) < 1

    notice = await db[Collections.NOTIFICATIONS].find_one({"user_id": user_id})
    assert notice["title"] == "You were punched out"
    # Never why: that is for the administrator.
    assert notice["body"] == f"You were punched out at {_clock(last_use)}. Please punch in again."

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    [auto] = [m for m in messages if m.startswith("Punched out automatically")]
    assert auto.startswith(
        "Punched out automatically — no keyboard or mouse use for 10 min (session ended "
    )


async def test_the_time_away_after_an_automatic_punch_out_says_why(
    admin_client, api_prefix, db
):
    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "gap@example.com")
    await _move_session_start(db, user_id, utc_now() - timedelta(hours=1))
    try:
        stopped = await client.post(
            f"{api_prefix}/screenshots/stopped",
            json={"reason": "IDLE", "at": (utc_now() - timedelta(minutes=30)).isoformat()},
        )
        assert stopped.status_code == 200, stopped.text
        assert (await _upload(client, api_prefix)).status_code == 201
        again = await client.post(
            f"{api_prefix}/attendance/punch-in", json={"location": OFFICE_LOCATION}
        )
        assert again.status_code == 200, again.text
        [gap] = again.json()["data"]["breaks"]
        assert gap["kind"] == "SCREEN_SHARE_STOPPED"
        assert gap["detail"] == "IDLE"
        assert gap["minutes"] == 30
    finally:
        await client.aclose()


async def test_a_last_seen_time_is_never_taken_from_hours_back(admin_client, api_prefix, db):
    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "old@example.com")
    await _move_session_start(db, user_id, utc_now() - timedelta(hours=8))
    try:
        stopped = await client.post(
            f"{api_prefix}/screenshots/stopped",
            json={
                "reason": "SCREEN_NOT_VISIBLE",
                "at": (utc_now() - timedelta(hours=6)).isoformat(),
            },
        )
        assert stopped.status_code == 200, stopped.text
    finally:
        await client.aclose()
    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    ended_at = record["sessions"][0]["punch_out"]["at"]
    assert abs((utc_now() - ended_at) - timedelta(hours=2)).total_seconds() < 60


async def test_no_screenshots_end_the_session_even_while_the_app_checks_in(
    admin_client, api_prefix, db
):
    from app.services.attendance import close_sessions_without_screenshots

    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "noshots@example.com")
    try:
        # Just punched in, with a screenshot: nothing to do.
        assert await close_sessions_without_screenshots() == 0

        # The app kept checking in, but the last screenshot is 40 minutes old
        # (the limit is 2 × 10 + 5 = 25 minutes).
        last_shot = utc_now() - timedelta(minutes=40)
        await _move_session_start(db, user_id, utc_now() - timedelta(hours=3))
        await db[Collections.SCREENSHOTS].update_many(
            {"user_id": user_id}, {"$set": {"captured_at": last_shot}}
        )
        assert (await client.post(f"{api_prefix}/screenshots/heartbeat")).status_code == 200
    finally:
        await client.aclose()

    assert await close_sessions_without_screenshots() == 1
    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    session = record["sessions"][0]
    assert session["closed_detail"] == "NO_SCREENSHOTS"
    # Ended at the last screenshot, not when the job noticed.
    assert abs((session["punch_out"]["at"] - last_shot).total_seconds()) < 1
    assert await close_sessions_without_screenshots() == 0

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    assert any(
        m.startswith("Punched out automatically — no screenshot arrived for 25 min (session ended ")
        for m in messages
    )


async def test_a_locked_screen_is_not_held_against_missing_screenshots(
    admin_client, api_prefix, db
):
    from app.services.attendance import close_sessions_without_screenshots

    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "lunch@example.com")
    await client.aclose()
    now = utc_now().replace(second=0, microsecond=0)
    last_shot = now - timedelta(minutes=40)
    await _move_session_start(db, user_id, now - timedelta(hours=3))
    await db[Collections.SCREENSHOTS].update_many(
        {"user_id": user_id}, {"$set": {"captured_at": last_shot}}
    )
    # Locked for 30 of those 40 minutes: 10 minutes without a screenshot.
    await db[Collections.ACTIVITY].insert_many(
        [
            {
                "user_id": user_id,
                "date": date_key(org_today()),
                "minute": last_shot + timedelta(minutes=5 + i),
                "locked_seconds": 60,
            }
            for i in range(30)
        ]
    )
    assert await close_sessions_without_screenshots() == 0

    # The lock shows in the admin's log as one line.
    entries = await _log(admin_client, api_prefix, user_id)
    locked = [entry for entry in entries if entry["kind"] == "SCREEN_LOCKED"]
    assert [entry["message"] for entry in locked] == ["Screen locked (30 min)"]
    assert locked[0]["until"] is not None


async def test_switching_to_home_while_punched_in_ends_the_session_at_the_switch(
    admin_client, api_prefix, db
):
    session = await invite_and_accept(admin_client, api_prefix, email="switch@example.com")
    user_id = session["user"]["id"]
    office = authed_client(session["tokens"]["access_token"])
    try:
        punched = await office.post(
            f"{api_prefix}/attendance/punch-in", json={"location": OFFICE_LOCATION}
        )
        assert punched.status_code == 200, punched.text
    finally:
        await office.aclose()
    await _move_session_start(db, user_id, utc_now() - timedelta(minutes=30))

    switched = await admin_client.patch(f"{api_prefix}/users/{user_id}", json={"work_mode": "WFH"})
    assert switched.status_code == 200, switched.text

    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    ended = record["sessions"][0]
    assert ended["closed_detail"] == "WORK_MODE_CHANGED"
    # At the switch: the 30 minutes before it count.
    assert abs((utc_now() - ended["punch_out"]["at"]).total_seconds()) < 30
    assert record["worked_minutes"] == 30


async def test_an_app_update_is_logged(admin_client, api_prefix):
    client, user_id = await _employee(admin_client, api_prefix, "upd@example.com", wfh=True)
    try:
        client.headers.update({**MAC_APP, "X-App-Version": "1.0.0"})
        assert (await client.get(f"{api_prefix}/attendance/today")).status_code == 200
        client.headers["X-App-Version"] = "1.0.1"
        assert (await client.get(f"{api_prefix}/attendance/today")).status_code == 200
        assert (await _upload(client, api_prefix)).status_code == 201
    finally:
        await client.aclose()

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    assert "App updated 1.0.0 → 1.0.1" in messages


def test_what_counts_as_use_of_the_keyboard_or_mouse():
    from app.services.attendance import _minute_used

    new = {"unseen_seconds": 0}
    assert _minute_used({**new, "keys": 1, "active_seconds": 1})
    assert _minute_used({**new, "clicks": 1, "active_seconds": 1})
    assert _minute_used({**new, "scrolls": 2, "active_seconds": 2})
    assert _minute_used({**new, "mouse_distance": 400, "active_seconds": 6})
    # Input the computer counted that the app could not see (a password field).
    assert _minute_used({"unseen_seconds": 20, "active_seconds": 20})
    # A twitch of the mouse (a bumped desk, a jiggler) is not use…
    assert not _minute_used({**new, "mouse_distance": 12, "active_seconds": 4})
    # …nor is input made by software, nor typing on a locked screen.
    assert not _minute_used(
        {**new, "mouse_distance": 900, "active_seconds": 30, "virtual_seconds": 30}
    )
    assert not _minute_used({**new, "keys": 8, "active_seconds": 5, "locked_seconds": 60})
    assert not _minute_used({**new, "screen_samples": 4, "screen_changes": 3})
    # Apps before 1.0.2 cannot tell a twitch from input they missed: any counts.
    assert _minute_used({"mouse_distance": 12, "active_seconds": 4})
    assert not _minute_used({"active_seconds": 0})


async def test_the_server_punches_out_after_seven_idle_minutes(admin_client, api_prefix, db):
    from app.services.attendance import close_idle_sessions

    client, user_id = await _punched_in_from_home(admin_client, api_prefix, "server-idle@example.com")
    client.headers.update(APP_102)
    try:
        today = (await client.get(f"{api_prefix}/attendance/today")).json()["data"]
        assert today["idle_punch_out_minutes"] == 7

        await _move_session_start(db, user_id, utc_now() - timedelta(hours=1))
        used = _minute(utc_now() - timedelta(minutes=12))
        rows = [_row(used, keys=40, clicks=3, active_seconds=50)]
        # Six quiet minutes, then a twitch of the mouse: not yet seven.
        rows += [_row(used + timedelta(minutes=n)) for n in range(1, 7)]
        saved = await client.post(f"{api_prefix}/activity", json={"minutes": rows})
        assert saved.status_code == 200, saved.text
        assert await close_idle_sessions() == 0

        later = [
            _row(used + timedelta(minutes=7), mouse_distance=9, active_seconds=3),
            _row(used + timedelta(minutes=8)),
        ]
        saved = await client.post(f"{api_prefix}/activity", json={"minutes": later})
        assert saved.status_code == 200, saved.text
        assert await close_idle_sessions() == 1
        assert await close_idle_sessions() == 0

        # The app, at its next check-in, hears it was punched out.
        beat = (await client.post(f"{api_prefix}/screenshots/heartbeat")).json()["data"]
        assert beat["punched_in"] is False
        assert beat["punched_out_automatically"] is True
    finally:
        await client.aclose()

    last_use = used + timedelta(minutes=1)
    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    session = record["sessions"][0]
    assert session["closed_detail"] == "IDLE"
    assert session["punch_out"]["note"] == "PC idle"
    # Ended at the end of the last minute with any use: the idle ones are not paid.
    assert abs((session["punch_out"]["at"] - last_use).total_seconds()) < 1

    notice = await db[Collections.NOTIFICATIONS].find_one({"user_id": user_id})
    assert notice["body"] == f"You were punched out at {_clock(last_use)}. Please punch in again."

    messages = [entry["message"] for entry in await _log(admin_client, api_prefix, user_id)]
    [auto] = [m for m in messages if m.startswith("Punched out automatically")]
    assert auto.startswith("Punched out automatically by the server — no keyboard or mouse use for ")
    assert auto.endswith(f"(session ended {_clock(last_use)})")


async def test_the_server_leaves_alone_who_it_cannot_judge(admin_client, api_prefix, db):
    from app.services.attendance import close_idle_sessions

    busy, busy_id = await _punched_in_from_home(admin_client, api_prefix, "busy@example.com")
    browser, _ = await _punched_in_from_home(admin_client, api_prefix, "browser@example.com")
    old, old_id = await _punched_in_from_home(admin_client, api_prefix, "old-app@example.com")
    busy.headers.update(APP_102)
    old.headers.update(MAC_APP)
    try:
        start = _minute(utc_now() - timedelta(minutes=20))
        for user_id in (busy_id, old_id):
            await db[Collections.ATTENDANCE].update_one(
                {"user_id": user_id}, {"$set": {"sessions.0.punch_in.at": start}}
            )
        # Used every few minutes — a scroll, a click: never seven quiet minutes.
        rows = [
            _row(start + timedelta(minutes=n), **({"scrolls": 1, "active_seconds": 1} if n % 5 == 0 else {}))
            for n in range(0, 19)
        ]
        assert (await busy.post(f"{api_prefix}/activity", json={"minutes": rows})).status_code == 200
        # An app before 1.0.2: a small mouse movement each minute still counts.
        rows = [
            {"minute": (start + timedelta(minutes=n)).isoformat(), "active_seconds": 2, "mouse_distance": 6}
            for n in range(0, 19)
        ]
        assert (await old.post(f"{api_prefix}/activity", json={"minutes": rows})).status_code == 200
        # The browser sends no activity at all: nothing to judge.
        assert await close_idle_sessions() == 0
        for client in (busy, browser, old):
            beat = (await client.post(f"{api_prefix}/screenshots/heartbeat")).json()["data"]
            assert beat["punched_in"] is True
            assert beat["punched_out_automatically"] is False
    finally:
        for client in (busy, browser, old):
            await client.aclose()


async def test_office_staff_on_the_website_are_punched_out_when_chrome_says_idle(
    admin_client, api_prefix, db
):
    session = await invite_and_accept(admin_client, api_prefix, email="office-idle@example.com")
    user_id = session["user"]["id"]
    office = authed_client(session["tokens"]["access_token"])
    try:
        today = (await office.get(f"{api_prefix}/attendance/today")).json()["data"]
        assert today["website_idle_check"] is True
        punched = await office.post(
            f"{api_prefix}/attendance/punch-in", json={"location": OFFICE_LOCATION}
        )
        assert punched.status_code == 200, punched.text
        await _move_session_start(db, user_id, utc_now() - timedelta(hours=1))

        last_use = utc_now() - timedelta(minutes=7)
        idle = await office.post(f"{api_prefix}/attendance/idle", json={"at": last_use.isoformat()})
        assert idle.status_code == 200, idle.text
        [ended] = idle.json()["data"]["sessions"]
        assert ended["closed_detail"] == "IDLE"
        assert ended["duration_minutes"] == 53
        # Every open tab may say so: once is enough.
        again = await office.post(f"{api_prefix}/attendance/idle", json={"at": last_use.isoformat()})
        assert again.status_code == 200 and again.json()["data"] is None
    finally:
        await office.aclose()

    record = await db[Collections.ATTENDANCE].find_one({"user_id": user_id})
    assert abs((record["sessions"][0]["punch_out"]["at"] - last_use).total_seconds()) < 1
    assert record["sessions"][0]["punch_out"]["note"] == "PC idle"
    notices = await db[Collections.NOTIFICATIONS].find({"user_id": user_id}).to_list(None)
    assert [n["body"] for n in notices] == [
        f"You were punched out at {_clock(last_use)}. Please punch in again."
    ]


async def test_the_website_idle_check_is_for_office_staff_and_can_be_turned_off(
    admin_client, api_prefix
):
    session = await invite_and_accept(admin_client, api_prefix, email="office-off@example.com")
    office = authed_client(session["tokens"]["access_token"])
    home, _ = await _employee(admin_client, api_prefix, "home-web@example.com", wfh=True)
    try:
        # Working from home: the desktop app watches, not the website.
        today = (await home.get(f"{api_prefix}/attendance/today")).json()["data"]
        assert today["website_idle_check"] is False

        settings = (await admin_client.get(f"{api_prefix}/settings")).json()["data"]
        assert settings["website_idle_check"] is True
        off = await admin_client.patch(f"{api_prefix}/settings", json={"website_idle_check": False})
        assert off.status_code == 200, off.text
        today = (await office.get(f"{api_prefix}/attendance/today")).json()["data"]
        assert today["website_idle_check"] is False
    finally:
        await office.aclose()
        await home.aclose()
        await admin_client.patch(f"{api_prefix}/settings", json={"website_idle_check": True})
