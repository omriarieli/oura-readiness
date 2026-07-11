#!/usr/bin/env python3
"""Daily Oura exercise-readiness check.

Pulls last night's sleep + today's readiness + recent HR/HRV trends + yesterday's
training load, applies personalised decision rules, and posts the verdict to ntfy.sh.

Reads `~/.oura_token` for the Oura personal access token and `~/.ntfy_topic` for
the ntfy.sh topic name. Both are 0600 to avoid accidental exposure.

Output language is purely physiological (HR, HRV, sleep, recovery, exercise) — no
references to substances, social context, etc., since the notification is read on
a phone lock screen.
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median

TOKEN_FILE = Path.home() / ".oura_token"
TOPIC_FILE = Path.home() / ".ntfy_topic"
NTFY_HOST = "https://ntfy.sh"
OURA = "https://api.ouraring.com/v2/usercollection"


def load(p):
    if not p.exists() or p.stat().st_size == 0:
        sys.exit(f"missing {p}")
    return p.read_text().strip()


def oura_get(token, path, **params):
    url = f"{OURA}/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["data"]


def parse_dt(s):
    return datetime.fromisoformat(s)


INTENSITY_RANK = {"easy": 1, "moderate": 2, "hard": 3}
TIER_NAMES = ["light", "moderate", "heavy", "very heavy"]


def day_load(day_str, activity_by_day, workouts):
    """Strain-aware training-load tier for one day.

    Volume (active kcal / longest-session minutes) sets a base tier, then the
    actual strain — Oura's per-workout `intensity` label plus the day's
    high-activity minutes (`high_activity_time`) — adjusts it. A low-intensity
    session is capped at 'moderate' however long or calorific (steady swims and
    walks shouldn't read as heavy), while a genuinely hard session is floored at
    'heavy' even if short or low-calorie. Note: the Oura ring does not measure
    in-water HR, so swim strain leans on the intensity label, which for steady
    swimming is typically easy/moderate and therefore capped.
    """
    act = activity_by_day.get(day_str, {})
    kcal = act.get("active_calories") or 0
    high_min = (act.get("high_activity_time") or 0) / 60
    day_workouts = [w for w in workouts if w["day"] == day_str]
    longest = total_min = 0.0
    rank = 0
    parts = []
    for w in day_workouts:
        rank = max(rank, INTENSITY_RANK.get((w.get("intensity") or "").lower(), 0))
        try:
            mins = (parse_dt(w["end_datetime"]) - parse_dt(w["start_datetime"])).total_seconds() / 60
            total_min += mins
            longest = max(longest, mins)
            parts.append(f"{w['activity']} {int(mins)}min")
        except Exception:
            pass

    # Volume tier from calories / duration (what the old logic used alone)
    if kcal >= 600 or longest >= 120:
        vol = 3
    elif kcal >= 400 or longest >= 90:
        vol = 2
    elif kcal >= 200:
        vol = 1
    else:
        vol = 0

    # Strain from Oura's per-workout intensity label. The 'hard' label is the
    # reliable "I actually pushed" signal: surface sports like surfing are
    # well-tracked (good HR capture) and get a real intensity, so a hard surf
    # reads as hard here. Swimming is not auto-tracked, stays unlabelled, and so
    # never reads as hard. high_activity_time / MET is NOT used to promote strain
    # — swims rack up high-MET minutes even at easy effort, which would wrongly
    # tag steady swims as heavy. It's kept only as a descriptor.
    if rank == 3:
        strain = "high"
    elif rank == 2:
        strain = "moderate"
    elif rank == 1 or day_workouts:
        strain = "low"
    elif high_min >= 8:
        strain = "moderate"        # unlabelled but real high-MET activity (e.g. a swim)
    else:
        strain = "none"

    # Strain caps or floors the volume tier so effort — not raw calories —
    # drives the load adjustment. The cap must distinguish a genuinely tracked
    # 'moderate' workout (rank 2, real HR-derived label — e.g. surfing, which
    # burns 600-1000 kcal at moderate intensity) from an unlabelled steady swim
    # (strain "moderate" only via the high_min fallback, rank 0). The former is
    # real volume and keeps its tier up to heavy; the latter stays capped.
    if strain == "high":
        vol = max(vol, 2)          # hard effort (e.g. a hard surf): at least heavy
    elif rank == 2:
        vol = min(vol, 2)          # tracked moderate effort (e.g. surf): volume counts, cap at heavy
    elif longest >= 120:
        vol = 2                    # very long but not hard: heavy (time-on-task is real load)
    else:
        vol = min(vol, 1)          # easy/steady or unlabelled swim: at most moderate

    return {
        "tier": TIER_NAMES[vol], "rank": vol, "kcal": kcal, "high_min": high_min,
        "longest": longest, "total_min": total_min, "strain": strain,
        "acts": ", ".join(parts) if parts else "rest day",
    }


def analyze(token):
    today = date.today()
    yesterday = today - timedelta(days=1)
    day_before = today - timedelta(days=2)
    thirty = today - timedelta(days=30)
    seven_ago = today - timedelta(days=7)

    sleep = oura_get(token, "sleep", start_date=str(thirty), end_date=str(today))
    daily_sleep = oura_get(token, "daily_sleep", start_date=str(thirty), end_date=str(today))
    readiness = oura_get(token, "daily_readiness", start_date=str(yesterday), end_date=str(today))
    workouts = oura_get(token, "workout", start_date=str(thirty), end_date=str(today))
    activity = oura_get(token, "daily_activity", start_date=str(thirty), end_date=str(today))

    longs = sorted([s for s in sleep if s.get("type") == "long_sleep"], key=lambda x: x["day"])
    if not longs:
        return None, "No long_sleep entries found in the last 30 days."

    last = longs[-1]
    last_hr = last.get("average_heart_rate") or 0
    last_hrv = last.get("average_hrv") or 0
    last_deep = (last.get("deep_sleep_duration") or 0) / 60
    last_tst = (last.get("total_sleep_duration") or 0) / 3600

    daily_by_day = {d["day"]: d for d in daily_sleep}
    last_score = daily_by_day.get(last["day"], {}).get("score") or 0

    today_str = str(today)
    rdy = next((r for r in readiness if r["day"] == today_str), readiness[-1] if readiness else None)
    rc = (rdy or {}).get("contributors", {}) or {}
    rc_rhr = rc.get("resting_heart_rate", 100)
    rc_hrv = rc.get("hrv_balance", 100)
    rd_score = (rdy or {}).get("score") or 0

    base_hr = median([s["average_heart_rate"] for s in longs if s.get("average_heart_rate")])
    base_hrv = median([s["average_hrv"] for s in longs if s.get("average_hrv")])
    base_score = median([d["score"] for d in daily_sleep if d.get("score")])
    base_deep = median([s["deep_sleep_duration"] / 60 for s in longs if s.get("deep_sleep_duration")])

    trend = []
    for s in longs[-3:]:
        d = s["day"]
        trend.append((d, s.get("average_heart_rate") or 0, s.get("average_hrv") or 0,
                      daily_by_day.get(d, {}).get("score") or 0))

    hrv_below_80 = sum(1 for s in longs[-2:] if (s.get("average_hrv") or 0) < 0.80 * base_hrv)

    activity_by_day = {a["day"]: a for a in activity}
    y = day_load(str(yesterday), activity_by_day, workouts)
    db = day_load(str(day_before), activity_by_day, workouts)
    y_kcal, y_total_min, y_longest = y["kcal"], y["total_min"], y["longest"]
    y_acts, load_tier = y["acts"], y["tier"]

    seven_kcal = sum((a.get("active_calories") or 0) for a in activity if a["day"] >= str(seven_ago))
    if len(activity) >= 7:
        weekly_median_kcal = sum((a.get("active_calories") or 0) for a in activity) / (len(activity) / 7)
    else:
        weekly_median_kcal = seven_kcal

    hrv_pct = (last_hrv / base_hrv) * 100 if base_hrv else 100
    hr_delta = last_hr - base_hr

    # Step A — sleep-based verdict
    verdict = "GO"
    reason = []

    if last_hrv < 0.70 * base_hrv:
        verdict, _ = "REST", reason.append(f"HRV {hrv_pct:.0f}% of baseline")
    elif hr_delta > 6:
        verdict, _ = "REST", reason.append(f"sleep HR +{hr_delta:.0f}")
    elif rc_rhr < 60 or rc_hrv < 60:
        verdict, _ = "REST", reason.append("readiness contributor low")
    elif last_score and last_score < 65:
        verdict, _ = "REST", reason.append(f"sleep score {last_score}")
    elif last_tst < 5.5:
        verdict, _ = "REST", reason.append(f"only {last_tst:.1f}h sleep")
    elif hrv_below_80 >= 2:
        verdict, _ = "REST", reason.append("2 consecutive nights HRV <80%")
    elif hrv_pct < 85:
        verdict, _ = "CAUTION", reason.append(f"HRV {hrv_pct:.0f}% of baseline")
    elif 3 <= hr_delta <= 6:
        verdict, _ = "CAUTION", reason.append(f"sleep HR +{hr_delta:.0f}")
    elif last_score and 65 <= last_score < 75:
        verdict, _ = "CAUTION", reason.append(f"sleep score {last_score}")
    elif rd_score and 60 <= rd_score < 75:
        verdict, _ = "CAUTION", reason.append(f"readiness {rd_score}")

    # Friday rule
    if today.weekday() == 4 and verdict == "GO":
        if abs(hr_delta) > 0.05 * base_hr or hrv_pct < 95:
            verdict = "CAUTION"
            reason.append("Friday + recovery not at baseline")

    # Step B — load adjustments (worsen only), driven by the strain-aware tier.
    # A steady session (capped at 'moderate' in day_load) can no longer trigger
    # the heavy/very-heavy bumps below, however many calories it burned.
    bump = {"GO": "CAUTION", "CAUTION": "REST", "REST": "REST"}

    if y["rank"] == 3:  # very heavy
        if verdict != "REST":
            verdict = bump[verdict]
            reason.append("deload — yesterday very heavy")
    elif y["rank"] == 2 and hrv_pct < 90:  # heavy + HRV below baseline
        verdict = bump[verdict]
        reason.append("heavy yesterday + HRV below baseline")

    if y["rank"] >= 2 and db["rank"] >= 2 and len(longs) >= 2:
        if longs[-1].get("average_hrv", 0) < longs[-2].get("average_hrv", 0):
            if verdict == "GO":
                verdict = "CAUTION"
                reason.append("2nd consecutive load day, HRV declining")

    if seven_kcal >= 2 * weekly_median_kcal and (hr_delta > 3 or hrv_pct < 90):
        if verdict != "REST":
            verdict = bump[verdict]
            reason.append("7-day load above usual range")

    return {
        "verdict": verdict, "reason": reason,
        "last_hr": last_hr, "last_hrv": last_hrv, "last_deep": last_deep,
        "last_tst": last_tst, "last_score": last_score, "rd_score": rd_score,
        "base_hr": base_hr, "base_hrv": base_hrv, "base_score": base_score, "base_deep": base_deep,
        "trend": trend, "y_kcal": y_kcal, "y_total_min": y_total_min,
        "y_longest": y_longest, "y_acts": y_acts, "load_tier": load_tier,
        "y_strain": y["strain"], "y_high_min": y["high_min"],
        "seven_kcal": seven_kcal, "weekly_median_kcal": weekly_median_kcal,
        "hrv_pct": hrv_pct, "hr_delta": hr_delta,
    }, None


def reasoning(a):
    """Build a 2-3 sentence synthesis of the verdict: dominant trigger,
    counter-positives, load context, and trend direction."""
    v = a["verdict"]
    parts = []

    # Primary driver — the most severe rule that fired
    if v == "REST":
        if a["hrv_pct"] < 70:
            parts.append(f"HRV {a['last_hrv']:.0f} ms is {a['hrv_pct']:.0f}% of baseline — below the 70% recovery threshold.")
        elif a["hr_delta"] > 6:
            parts.append(f"Sleep HR is +{a['hr_delta']:.0f} bpm above baseline ({a['last_hr']:.0f} vs {a['base_hr']:.0f}) — system still under load.")
        elif a["last_tst"] < 5.5:
            parts.append(f"Only {a['last_tst']:.1f}h of sleep — below the 5.5h floor for hard exertion.")
        elif a["last_score"] < 65:
            parts.append(f"Sleep score {a['last_score']} is in the rest-only band.")
        else:
            parts.append("Multiple recovery metrics below threshold.")
    elif v == "CAUTION":
        if a["hrv_pct"] < 85:
            parts.append(f"HRV is {a['hrv_pct']:.0f}% of baseline ({a['last_hrv']:.0f} vs {a['base_hrv']:.0f} ms) — partial recovery.")
        elif 3 <= a["hr_delta"] <= 6:
            parts.append(f"Sleep HR is +{a['hr_delta']:.0f} bpm above baseline ({a['last_hr']:.0f} vs {a['base_hr']:.0f}) — borderline.")
        elif a["last_score"] and a["last_score"] < 75:
            parts.append(f"Sleep score {a['last_score']} below your typical {a['base_score']:.0f}.")
        else:
            parts.append("Recovery is close to but not at baseline.")
    else:  # GO
        parts.append("All recovery metrics at or above baseline.")

    # Counter-positives (only mention when verdict is CAUTION/REST and something is good)
    if v != "GO":
        good = []
        if a["hrv_pct"] >= 95:
            good.append(f"HRV {a['last_hrv']:.0f} ms is at baseline")
        if a["last_score"] and a["last_score"] >= a["base_score"]:
            good.append(f"sleep score {a['last_score']} is solid")
        if a["last_deep"] >= a["base_deep"]:
            good.append(f"deep sleep {a['last_deep']:.0f} min is at baseline")
        if good:
            parts.append(f"Offsetting: {', '.join(good[:2])}.")

    # Load context
    if a["load_tier"] in ("heavy", "very heavy"):
        if a["hrv_pct"] >= 90 and v != "REST":
            parts.append(f"Yesterday was {a['load_tier']} ({a['y_kcal']:.0f} kcal, {a['y_acts']}) — strong HRV prevented a further downgrade.")
        elif a["hrv_pct"] < 90:
            parts.append(f"Yesterday was {a['load_tier']} ({a['y_kcal']:.0f} kcal) and HRV is below 90% — load adjustment applied.")
        else:
            parts.append(f"Yesterday was {a['load_tier']} ({a['y_kcal']:.0f} kcal, {a['y_acts']}).")

    # Trend direction
    if len(a["trend"]) >= 2:
        prev_hrv = a["trend"][-2][2] or 0
        cur_hrv = a["trend"][-1][2] or 0
        if prev_hrv and cur_hrv > prev_hrv * 1.10:
            parts.append(f"HRV recovering: {prev_hrv:.0f} → {cur_hrv:.0f} ms.")
        elif prev_hrv and cur_hrv < prev_hrv * 0.85:
            parts.append(f"HRV declining: {prev_hrv:.0f} → {cur_hrv:.0f} ms.")

    return " ".join(parts)


def format_output(a):
    v = a["verdict"]
    icon = {"GO": "🟢", "CAUTION": "🟡", "REST": "🔴"}[v]
    cap = {
        "GO": "full intensity OK",
        "CAUTION": "moderate only (≤45min, no max effort)",
        "REST": "walking only today",
    }[v]
    title = f"{icon} {v} — {cap}"

    def m(ok, warn):
        return "✓" if ok else ("⚠" if warn else "✗")

    body = "📊 Last night vs baseline\n"
    body += f"• Sleep HR: {a['last_hr']:.0f} bpm (base {a['base_hr']:.0f}, {a['hr_delta']:+.0f}) {m(a['hr_delta']<=3, a['hr_delta']<=6)}\n"
    body += f"• HRV: {a['last_hrv']:.0f} ms (base {a['base_hrv']:.0f}, {a['hrv_pct']:.0f}%) {m(a['hrv_pct']>=90, a['hrv_pct']>=75)}\n"
    body += f"• Sleep score: {a['last_score']} (base {a['base_score']:.0f}) {m(a['last_score']>=a['base_score']-5, a['last_score']>=70)}\n"
    body += f"• Deep sleep: {a['last_deep']:.0f} min (base {a['base_deep']:.0f}) {m(a['last_deep']>=a['base_deep']-10, a['last_deep']>=30)}\n"
    body += f"• Readiness: {a['rd_score']}\n\n"
    body += f"🏋️ Yesterday: {a['y_kcal']:.0f} kcal / {a['y_total_min']:.0f} min — {a['load_tier']} ({a['y_strain']} strain)\n"
    body += f"{a['y_acts']}\n"
    body += f"7-day load: {a['seven_kcal']:.0f} kcal (~{a['weekly_median_kcal']:.0f} weekly median)\n\n"
    body += "📈 Last 3 nights (HR / HRV / score)\n"
    for d, hr, hrv, sc in a["trend"]:
        body += f"• {d}: {hr:.0f} / {hrv:.0f} / {sc}\n"
    body += f"\n💡 Why: {reasoning(a)}"
    return title, body


def push_ntfy(topic, title, body, priority="default"):
    url = f"{NTFY_HOST}/{topic}"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Priority": priority,
            "Tags": "muscle",
            "Content-Type": "text/plain; charset=utf-8",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def main():
    no_push = "--no-push" in sys.argv
    token = load(TOKEN_FILE)
    topic = None if no_push else load(TOPIC_FILE)
    try:
        result, err = analyze(token)
        if err:
            if topic:
                push_ntfy(topic, "⚠ Recovery check error", err)
            print(f"data error: {err}", file=sys.stderr)
            sys.exit(1)
        title, body = format_output(result)
        if topic:
            push_ntfy(topic, title, body)
        print(title)
        print(body)
    except Exception as e:
        if topic:
            push_ntfy(topic, "⚠ Recovery check error", f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
