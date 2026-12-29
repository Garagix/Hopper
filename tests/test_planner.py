"""Regeln des Planers, ohne echte Prozesse: Die Uhr und der Start der Worker sind ersetzt."""

import os
from datetime import datetime

import pytest

from hopper import proc, runs
from hopper.clock import DAY, MINUTE, from_local, zone
from hopper.planner import Planner

TZ = zone("Europe/Berlin")


def ms(text):
    return from_local(datetime.fromisoformat(text), TZ)


START = ms("2026-12-29T06:00")  # ein Dienstag


class Child:
    def poll(self):
        return None


@pytest.fixture
def plan(env):
    launched = []
    me = os.getpid()

    def launch(settings, run_id):
        launched.append(run_id)
        if planner.workers_report:  # der Testprozess spielt den lebenden Worker
            env.store.update_run(run_id, worker_pid=me, worker_start=proc.start_time(me))
        return Child()

    planner = Planner(env.settings, env.store, launch)
    planner.launched = launched
    planner.workers_report = True
    return planner


def finish(env, name, status="success", at=START):
    """Beendet den laufenden Lauf eines Jobs, wie es sein Worker täte."""
    run = next(r for r in env.store.active() if r["job"] == name)
    env.store.update_run(run["id"], status=status, started_at=run["launched_at"], ended_at=at)


def add(env, name, trigger="manual", now=START):
    job = next(j for j in env.jobs() if j.name == name)
    return runs.enqueue(env.store, env.settings, job, trigger, "test", now=now)


def test_cron_fires_once_per_minute(env, plan):
    env.job(cron="0 6 * * *")
    for second in (0, 2, 30, 59):
        plan.tick(env.jobs(), START + second * 1000)
    assert env.statuses() == {"a#1": "starting"}
    run = env.store.runs()[0]
    assert (run["trigger"], run["scheduled_for"]) == ("cron", START)


def test_catch_up_after_pause(env, plan):
    env.job("fuenf", cron="5 6 * * *", allowParallel=True)
    env.job("frueh", cron="1 6 * * *")
    plan.tick(env.jobs(), START)
    plan.tick(env.jobs(), START + 12 * MINUTE)  # 06:03 bis 06:12 wird nachgeholt, 06:01 verfällt
    assert env.statuses() == {"fuenf#1": "starting"}


def test_disabled_and_broken_jobs_do_not_fire(env, plan):
    env.job("aus", cron="0 6 * * *", enabled=False)
    env.job("kaputt", "fehlt.hwf", cron="0 6 * * *")
    plan.tick(env.jobs(), START)
    assert env.statuses() == {}


def test_start_at_boundary(env, plan):
    env.job(cron="* * * * *", cronStartAt="2026-12-29T06:02", allowParallel=True)
    for minute in range(4):
        plan.tick(env.jobs(), START + minute * MINUTE)
    assert [r["scheduled_for"] for r in env.store.runs()[::-1]] == [START + 2 * MINUTE, START + 3 * MINUTE]


def test_autumn_hour_fires_once(env, plan):
    env.job(cron="30 2 * * *", allowParallel=True)
    first = ms("2027-10-31T02:30")
    plan.tick(env.jobs(), first)
    env.store.set_state("last_tick_minute", first + 59 * MINUTE)
    plan.tick(env.jobs(), first + 60 * MINUTE)  # wieder 02:30 Uhr
    assert len(env.store.runs()) == 1


def test_schedule_skips_while_previous_runs(env, plan):
    env.job(cron="* * * * *")
    plan.tick(env.jobs(), START)
    plan.tick(env.jobs(), START + MINUTE)
    assert env.statuses() == {"a#1": "starting", "a#2": "skipped"}
    assert "läuft noch" in env.store.runs()[0]["message"]


def test_manual_start_waits_for_same_job(env, plan):
    env.job()
    first, second = add(env, "a"), add(env, "a", now=START + 1)
    plan.tick(env.jobs(), START)
    assert plan.launched == [first]
    waiting = env.store.run(second)
    assert waiting["status"] == "queued" and waiting["wait_for"] == first
    finish(env, "a")
    plan.tick(env.jobs(), START + 2000)
    assert plan.launched == [first, second]
    assert env.store.run(second)["wait_reason"] == ""


def test_parallel_slots_oldest_first(env, plan):
    ids = []
    for i, name in enumerate("abcde"):
        env.job(name)
        ids.append(add(env, name, now=START + i))
    plan.tick(env.jobs(), START + 10)
    assert plan.launched == ids[:3]
    assert "freien Platz (alle 3 belegt)" in env.store.run(ids[3])["wait_reason"]
    finish(env, "b")
    plan.tick(env.jobs(), START + 20)
    assert plan.launched == ids[:4]


def test_lock_groups(env, plan):
    env.job("a", lockGroups=["DWH"])
    env.job("b", lockGroups=["dwh", "x"])
    env.job("c", lockGroups=["y"])
    a, b, c = add(env, "a"), add(env, "b", now=START + 1), add(env, "c", now=START + 2)
    plan.tick(env.jobs(), START + 10)
    assert plan.launched == [a, c]
    assert env.store.run(b)["wait_reason"] == "Wartet auf Sperrgruppe 'dwh' (belegt von Job a)."
    finish(env, "a")
    plan.tick(env.jobs(), START + 20)
    assert plan.launched == [a, c, b]


def test_max_wait(env, plan):
    env.job(maxWaitMinutes=10)
    add(env, "a")
    late = add(env, "a", now=START + 1)
    plan.tick(env.jobs(), START + 10 * MINUTE)
    assert env.store.run(late)["status"] == "queued"
    plan.tick(env.jobs(), START + 11 * MINUTE)
    assert env.store.run(late)["status"] == "skipped"
    assert env.store.events()[0]["kind"] == "wartezeit-ueberschritten"


def test_follow_ups(env, plan):
    env.job("a")
    env.job("b")
    env.job("c", after=["A", "b"])  # nach jedem erfolgreichen Lauf eines der beiden
    env.job("aus", after=["a"], enabled=False)
    add(env, "a")
    add(env, "b", now=START + 1)
    plan.tick(env.jobs(), START + 10)
    finish(env, "a")
    finish(env, "b", "failed")
    plan.tick(env.jobs(), START + 20)
    plan.tick(env.jobs(), START + 30)
    assert env.statuses() == {"a#1": "success", "b#1": "failed", "c#1": "starting"}
    assert env.store.runs()[0]["triggered_by"] == "a"


def test_paused_or_deleted_job_in_queue(env, plan):
    env.job("a")
    env.job("b")
    env.job("c")
    add(env, "a", "webhook"), add(env, "b", "manual"), add(env, "c")
    env.job("a", enabled=False)
    env.job("b", enabled=False)
    (env.job_folder / "c.json").unlink()
    plan.tick(env.jobs(), START)
    assert env.statuses() == {"a#1": "skipped", "b#1": "starting", "c#1": "skipped"}


def test_failed_launch(env, plan):
    env.job()
    run_id = add(env, "a")

    def broken(settings, run_id):
        raise OSError("kein Speicher")

    plan.launch = broken
    plan.tick(env.jobs(), START)
    assert env.store.run(run_id)["status"] == "failed"
    assert "kein Speicher" in env.store.run(run_id)["message"]


def test_worker_that_never_reports_is_lost(env, plan):
    plan.workers_report = False
    env.job()
    run_id = add(env, "a")
    plan.tick(env.jobs(), START)
    plan.tick(env.jobs(), START + 29_000)
    assert env.store.run(run_id)["status"] == "starting"
    plan.tick(env.jobs(), START + 31_000)
    assert env.store.run(run_id)["status"] == "lost"
    assert env.store.steps(run_id)[0]["status"] == "lost"


def test_deadline(env, plan):
    for name in ("puenktlich", "spaet", "nie", "sonntags"):
        days = [7] if name == "sonntags" else [1, 2, 3, 4, 5]
        env.job(name, deadline="06:30", deadlineDays=days)
    add(env, "puenktlich"), add(env, "spaet")
    plan.tick(env.jobs(), START)
    finish(env, "puenktlich", at=START + 20 * MINUTE)
    finish(env, "spaet", at=START + 31 * MINUTE)
    plan.tick(env.jobs(), START + 29 * MINUTE)
    assert env.store.events() == []
    plan.tick(env.jobs(), START + 32 * MINUTE)
    plan.tick(env.jobs(), START + 33 * MINUTE)
    missed = {e["job"]: e["text"] for e in env.store.events() if e["kind"] == "frist-verpasst"}
    assert missed.keys() == {"spaet", "nie"}
    assert "erst nach der Frist" in missed["spaet"] and "noch kein Lauf" in missed["nie"]


def test_unusual_duration(env):
    env.job()
    for i, minutes in enumerate([10, 10, 12, 10, 300]):
        run_id = add(env, "a", now=START + i)
        env.store.update_run(run_id, status="success", started_at=START, ended_at=START + minutes * MINUTE)
    assert runs.expectation(env.store, env.settings, "a", START) == (10 * MINUTE, 40 * MINUTE)
    env.store.db.execute("DELETE FROM run WHERE id = ?", (run_id,))
    assert runs.expectation(env.store, env.settings, "a", START) == (10 * MINUTE, 0)  # erst ab 5 Läufen


def test_retention(env, plan):
    env.job()
    old, open_run, new = add(env, "a"), add(env, "a"), add(env, "a", now=START + 80 * DAY)
    for run_id in (old, new):
        env.store.update_run(run_id, status="success")
        log = runs.log_path(env.settings, run_id)
        log.parent.mkdir(parents=True)
        log.write_text("x")
    assert runs.delete_old(env.store, env.settings, START + 91 * DAY) == 1
    assert not env.store.run(old) and env.store.run(open_run) and env.store.run(new)
    assert not runs.log_path(env.settings, old).parent.parent.exists()
    assert env.store.steps(old) == []
