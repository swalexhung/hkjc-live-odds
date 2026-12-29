#!/usr/bin/env python3
"""
HKJC Automated Live Odds Tracker for GitHub Actions (Zero External Dependencies).

Auto-discovers any local HKJC raceday (ST or HV), preserves all existing snapshots
(including 'manual'), and appends snapshots at:
  - 0300 (03:00 HKT on racedays)
  - R1-60m (60 min before Race 1 post_time)
  - R{n}-15m, R{n}-5m, R{n}-3m, R{n}-1m (for each race n=1..N)
  - R{n}_payout (immediately upon payout confirmation, capturing remaining races n+1..N)

After every capture, commits and pushes `data/live_odds_{YYYY-MM-DD}_{ST|HV}.json` to GitHub.
"""
import argparse
import gzip
import json
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone

HKT = timezone(timedelta(hours=8))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
RACECARD_QUERY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hkjc_racecard_query.graphql")
HKJC_GQL_URL = "https://info.cld.hkjc.com/graphql/base/"
LOCAL_HORSE_ID_RE = re.compile(r"^HK_\d{4}_[A-Z]\d{3}$")

HORSE_ODDS_QUERY = """
query racing($date: String, $venueCode: String, $oddsTypes: [OddsType], $raceNo: Int) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) {
      id
      status
      sellStatus
      oddsType
      lastUpdateTime
      guarantee
      minTicketCost
      name_en
      name_ch
      leg {
        number
        races
      }
      cWinSelections {
        composite
        name_ch
        name_en
        starters
      }
      oddsNodes {
        combString
        oddsValue
        hotFavourite
        oddsDropValue
        bankerOdds {
          combString
          oddsValue
        }
      }
    }
  }
}
"""


def now_hkt():
    return datetime.now(HKT)


def iso_hkt(dt=None):
    return (dt or now_hkt()).isoformat(timespec="seconds")


def parse_float(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.upper() in ("SCR", "N/A", "---", "REF"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def gql_post(payload_dict, retries=3):
    payload = json.dumps(payload_dict).encode("utf-8")
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                HKJC_GQL_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                data = json.loads(raw.decode("utf-8"))
            if "errors" in data:
                raise RuntimeError(f"GraphQL error: {data['errors']}")
            return data
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"HKJC GraphQL failed after {retries} retries: {last_err}")


def discover_local_meeting(race_date):
    """Discover today's local HKJC meeting (ST or HV) using the whitelisted racecard query."""
    with open(RACECARD_QUERY_PATH, "r", encoding="utf-8") as f:
        rc_query = f.read()

    ymd = race_date.replace("-", "")
    for venue in ("ST", "HV"):
        try:
            data = gql_post({"query": rc_query, "variables": {"date": race_date, "venueCode": venue}}, retries=3)
        except Exception as e:
            print(f"[{iso_hkt()}] Racecard check failed for {race_date} {venue}: {e}", flush=True)
            continue
        meetings = (data.get("data") or {}).get("raceMeetings") or []
        for m in meetings:
            races = m.get("races") or []
            if not races:
                continue
            # Verify every runner is a local HK horse AND carries YYYYMMDD + venue + raceNo prefix
            prefix = f"{ymd}{venue}"
            valid = True
            for r in races:
                rno = str(r.get("no", "")).zfill(2)
                runners = r.get("runners") or []
                if not runners:
                    valid = False
                    break
                for x in runners:
                    hid = str((x.get("horse") or {}).get("id") or "")
                    rid = str(x.get("id") or "")
                    if not (LOCAL_HORSE_ID_RE.match(hid) and rid.startswith(f"{prefix}{rno}")):
                        valid = False
                        break
                if not valid:
                    break
            if valid:
                return venue, races
    return None, []


def fetch_race_pools(race_date, venue, race_no, odds_types=("WIN", "PLA", "QIN", "QPL"), retries=3):
    data = gql_post(
        {
            "operationName": "racing",
            "variables": {
                "date": race_date,
                "venueCode": venue,
                "raceNo": int(race_no),
                "oddsTypes": list(odds_types),
            },
            "query": HORSE_ODDS_QUERY,
        },
        retries=retries,
    )
    meetings = (data.get("data") or {}).get("raceMeetings") or []
    if not meetings:
        return []
    return meetings[0].get("pmPools") or []


def check_official_result_posted(race_date, race_no):
    try:
        ymd = race_date.replace("-", "/")
        url = f"https://racing.hkjc.com/zh-hk/local/information/localresults?racedate={ymd}&RaceNo={race_no}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        return ("派彩" in html) and ("獨贏" in html) and ("連贏" in html)
    except Exception:
        return False


def parse_hhmm(post_time_str):
    """Extract HH:MM (HKT) from ISO string like '2026-12-26T12:30:00+08:00' or '12:30'."""
    if not post_time_str:
        return None
    s = str(post_time_str).strip()
    m = re.search(r"(\d{2}:\d{2})", s)
    return m.group(1) if m else None


def init_or_load_json(race_date, venue, discovered_races):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, f"live_odds_{race_date}_{venue}.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return path, data

    races_dict = {}
    valid_races = [r for r in (discovered_races or []) if str(r.get("no") or "").strip().isdigit()]
    for r in sorted(valid_races, key=lambda x: int(str(x["no"]).strip())):
        rno = str(int(str(r["no"]).strip()))
        pt = parse_hhmm(r.get("postTime")) or "12:30"
        latest_runners = []
        valid_runners = [y for y in (r.get("runners") or []) if str(y.get("no") or "").strip().isdigit()]
        for x in sorted(valid_runners, key=lambda y: int(str(y["no"]).strip())):
            latest_runners.append({
                "horse_no": int(str(x["no"]).strip()),
                "horse_name": x.get("name_ch") or x.get("name_en") or "",
                "win_odds": None,
                "place_odds": None,
                "win_drop_vs_0300_pct": None,
                "win_drop_vs_t15_pct": None,
            })
        races_dict[rno] = {
            "post_time": pt,
            "snapshots": {},
            "latest_runners": latest_runners,
            "top4_q_odds": None,
            "top4_qp_odds": None,
            "last_sell_status": None,
        }

    data = {
        "race_date": race_date,
        "venue": venue,
        "updated_at": iso_hkt(),
        "last_trigger_tag": None,
        "next_race_no": 1,
        "races": races_dict,
    }
    return path, data


def parse_pools_into_snapshot(pools, race_obj, captured_at):
    by_type = {p.get("oddsType"): p for p in pools if p.get("oddsType")}
    win_pool = by_type.get("WIN") or {}
    pla_pool = by_type.get("PLA") or {}
    qin_pool = by_type.get("QIN") or {}
    qpl_pool = by_type.get("QPL") or {}

    hkjc_updated_at = (
        win_pool.get("lastUpdateTime")
        or pla_pool.get("lastUpdateTime")
        or qin_pool.get("lastUpdateTime")
    )
    sell_status = (
        win_pool.get("sellStatus")
        or win_pool.get("status")
        or pla_pool.get("sellStatus")
    )

    runners = {}
    for node in win_pool.get("oddsNodes") or []:
        c = str(node.get("combString", "")).lstrip("0") or "0"
        runners.setdefault(c, {"win": None, "pla": None})["win"] = parse_float(node.get("oddsValue"))
    for node in pla_pool.get("oddsNodes") or []:
        c = str(node.get("combString", "")).lstrip("0") or "0"
        runners.setdefault(c, {"win": None, "pla": None})["pla"] = parse_float(node.get("oddsValue"))

    # If race_obj has predefined top4 (e.g. from prediction), use it; otherwise dynamically pick top 4 win favorites!
    def resolve_top4(template_obj):
        if template_obj and template_obj.get("banker") and template_obj.get("top4"):
            return template_obj["banker"], list(template_obj["top4"])
        valid = [(int(k), v["win"]) for k, v in runners.items() if v.get("win") is not None and k.isdigit()]
        valid.sort(key=lambda x: x[1])
        if len(valid) >= 4:
            top4 = [x[0] for x in valid[:4]]
            return top4[0], top4
        return None, []

    def build_pair_odds(pool_obj, template_obj):
        banker, top4 = resolve_top4(template_obj)
        if not banker or not top4:
            return None
        lookup = {}
        for node in pool_obj.get("oddsNodes") or []:
            cs = str(node.get("combString", ""))
            parts = [p.lstrip("0") for p in cs.split(",") if p.strip()]
            if len(parts) == 2:
                val = parse_float(node.get("oddsValue"))
                lookup[(parts[0], parts[1])] = val
                lookup[(parts[1], parts[0])] = val
        pairs = {}
        for other in top4:
            if other == banker:
                continue
            pairs[f"{banker}-{other}"] = lookup.get((str(banker), str(other)))
        return {"banker": banker, "top4": top4, "pairs": pairs}

    top4_q = build_pair_odds(qin_pool, race_obj.get("top4_q_odds"))
    top4_qp = build_pair_odds(qpl_pool, race_obj.get("top4_qp_odds") or race_obj.get("top4_q_odds"))

    return {
        "captured_at": captured_at,
        "hkjc_updated_at": hkjc_updated_at,
        "sell_status": sell_status,
        "runners": runners,
        "top4_q_odds": top4_q,
        "top4_qp_odds": top4_qp,
    }


def update_latest_runners(race_obj, snap, race_no):
    snaps = race_obj.get("snapshots") or {}
    base_0300 = (snaps.get("0300") or snaps.get("manual") or {}).get("runners") or {}
    base_t15 = (snaps.get(f"R{race_no}-15m") or {}).get("runners") or {}
    curr_runners = snap.get("runners") or {}

    def pct_drop(curr, base):
        if curr is None or base is None or base <= 0:
            return None
        return round((curr - base) / base * 100.0, 1)

    latest = race_obj.get("latest_runners") or []
    for r in latest:
        hno = str(r.get("horse_no"))
        c = curr_runners.get(hno) or {}
        w, p = c.get("win"), c.get("pla")
        if w is not None:
            r["win_odds"] = w
        if p is not None:
            r["place_odds"] = p
        b0 = (base_0300.get(hno) or {}).get("win")
        b15 = (base_t15.get(hno) or {}).get("win")
        r["win_drop_vs_0300_pct"] = pct_drop(w, b0)
        r["win_drop_vs_t15_pct"] = pct_drop(w, b15)
    race_obj["latest_runners"] = latest


def compute_next_race_no(data, paid_races):
    for rn in sorted(int(k) for k in data["races"].keys()):
        if rn not in paid_races:
            st = (data["races"][str(rn)].get("last_sell_status") or "").upper()
            if st not in ("PAYOUT", "FINAL", "PAYING", "CLOSED", "DEFINED"):
                return rn
    return None


def git_commit_and_push(json_path, trigger_tag, race_date, venue, retries=3):
    rel_path = os.path.relpath(json_path, REPO_ROOT)
    msg = f"[odds] {race_date} {venue} {trigger_tag} ({iso_hkt()})"
    for attempt in range(1, retries + 1):
        try:
            subprocess.run(["git", "-C", REPO_ROOT, "add", rel_path], check=True)
            diff = subprocess.run(["git", "-C", REPO_ROOT, "diff", "--cached", "--quiet"])
            if diff.returncode == 0:
                return True
            subprocess.run(["git", "-C", REPO_ROOT, "commit", "-m", msg], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "-C", REPO_ROOT, "pull", "--rebase", "--autostash", "origin", "main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", REPO_ROOT, "push", "origin", "main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:
            if attempt < retries:
                time.sleep(2 ** attempt)
            else:
                print(f"[{iso_hkt()}] WARNING git push failed after {retries} retries: {e}", flush=True)
    return False


def capture_and_sync(json_path, data, trigger_tag, race_nos, paid_races, do_push=True):
    race_date = data["race_date"]
    venue = data["venue"]
    ts = iso_hkt()
    ok_races = []

    for rn in race_nos:
        rk = str(rn)
        if rk not in data["races"]:
            continue
        race_obj = data["races"][rk]
        try:
            pools = fetch_race_pools(race_date, venue, rn, retries=3)
            if not pools:
                continue
            snap = parse_pools_into_snapshot(pools, race_obj, ts)
            race_obj.setdefault("snapshots", {})[trigger_tag] = snap
            if snap.get("top4_q_odds") is not None:
                race_obj["top4_q_odds"] = snap["top4_q_odds"]
            if snap.get("top4_qp_odds") is not None:
                race_obj["top4_qp_odds"] = snap["top4_qp_odds"]
            if snap.get("sell_status") is not None:
                race_obj["last_sell_status"] = snap["sell_status"]
            update_latest_runners(race_obj, snap, rn)
            ok_races.append(rn)
        except Exception as e:
            print(f"[{iso_hkt()}] ERROR R{rn} ({trigger_tag}): {e}", flush=True)

    data["updated_at"] = ts
    data["last_trigger_tag"] = trigger_tag
    data["next_race_no"] = compute_next_race_no(data, paid_races)

    tmp = json_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, json_path)

    pushed = git_commit_and_push(json_path, trigger_tag, race_date, venue) if do_push else False
    print(
        f"[{iso_hkt()}] DONE last_trigger_tag={trigger_tag} | races={ok_races} | "
        f"next_race_no={data['next_race_no']} | git_push={'OK' if pushed else 'SKIP/FAIL'}",
        flush=True,
    )
    return data


def parse_post_dt(race_date, hhmm):
    y, m, d = [int(x) for x in race_date.split("-")]
    hh, mm = [int(x) for x in hhmm.split(":")]
    return datetime(y, m, d, hh, mm, 0, tzinfo=HKT)


def is_race_paid_out(race_date, venue, race_no):
    try:
        pools = fetch_race_pools(race_date, venue, race_no, odds_types=("WIN",), retries=2)
        for p in pools:
            st = (p.get("sellStatus") or p.get("status") or "").upper()
            if st in ("PAYOUT", "FINAL", "PAYING", "DEFINED", "DIVIDEND"):
                return True, st
    except Exception:
        pass
    if check_official_result_posted(race_date, race_no):
        return True, "LOCALRESULTS_PAYOUT"
    return False, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["0300", "day", "night", "force"], default="force")
    ap.add_argument("--date", type=str, default=None, help="Override HKT YYYY-MM-DD")
    ap.add_argument("--max-mins", type=float, default=350.0, help="Max runtime minutes before graceful exit")
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    race_date = args.date or now_hkt().strftime("%Y-%m-%d")
    do_push = not args.no_push

    # Check if existing JSON already exists for today (e.g. seeded before discovery)
    venue, discovered_races = discover_local_meeting(race_date)
    if not venue:
        # Fallback: check if a JSON file already exists in data/ for today
        for v in ("ST", "HV"):
            if os.path.exists(os.path.join(DATA_DIR, f"live_odds_{race_date}_{v}.json")):
                venue = v
                break
    if not venue:
        print(f"[{iso_hkt()}] No local HKJC race meeting found for {race_date}. Exiting.", flush=True)
        return

    json_path, data = init_or_load_json(race_date, venue, discovered_races)
    race_nos = sorted(int(k) for k in data["races"].keys())
    post_times = {rn: parse_post_dt(race_date, data["races"][str(rn)]["post_time"]) for rn in race_nos}
    r1_hour = post_times[1].hour
    is_night = r1_hour >= 17

    print(f"[{iso_hkt()}] Meeting {race_date} {venue} ({len(race_nos)} races, R1={post_times[1].strftime('%H:%M')} HKT, night={is_night}, mode={args.mode})", flush=True)

    if args.mode == "0300":
        capture_and_sync(json_path, data, "0300", race_nos, set(), do_push=do_push)
        return

    if args.mode == "day" and is_night:
        print(f"[{iso_hkt()}] Today is a night meeting (R1={post_times[1].strftime('%H:%M')}); skipping day job.", flush=True)
        return
    if args.mode == "night" and not is_night:
        print(f"[{iso_hkt()}] Today is a day/twilight meeting (R1={post_times[1].strftime('%H:%M')}); skipping night job.", flush=True)
        return

    # Build all scheduled events for today
    events = [(post_times[1] - timedelta(minutes=60), "R1-60m", list(race_nos))]
    for rn in race_nos:
        pt = post_times[rn]
        events.append((pt - timedelta(minutes=15), f"R{rn}-15m", [rn]))
        events.append((pt - timedelta(minutes=5), f"R{rn}-5m", [rn]))
        events.append((pt - timedelta(minutes=3), f"R{rn}-3m", [rn]))
        events.append((pt - timedelta(minutes=1), f"R{rn}-1m", [rn]))
    events.sort(key=lambda x: x[0])

    done_tags = set()
    for rn in race_nos:
        for k in (data["races"][str(rn)].get("snapshots") or {}).keys():
            done_tags.add(k)

    paid_races = set()
    now = now_hkt()
    for rn in race_nos:
        if f"R{rn}_payout" in done_tags or now > post_times[rn] + timedelta(minutes=20):
            paid_races.add(rn)

    # Mark already-expired pre-race events (> 2 min late) as skipped so we never pollute old races
    for fire_dt, tag, _ in events:
        if tag == "R1-60m":
            if now >= post_times[1]:
                done_tags.add(tag)
        elif now > fire_dt + timedelta(minutes=2):
            done_tags.add(tag)

    deadline = time.time() + args.max_mins * 60.0
    last_payout_poll = {}

    while len(paid_races) < len(race_nos):
        if time.time() >= deadline:
            print(f"[{iso_hkt()}] Reached max runtime ({args.max_mins}m). Exiting gracefully.", flush=True)
            break

        now = now_hkt()

        for fire_dt, tag, target_races in events:
            if tag in done_tags:
                continue
            max_late = timedelta(minutes=55) if tag == "R1-60m" else timedelta(minutes=2)
            if now > fire_dt + max_late:
                done_tags.add(tag)
                continue
            if now >= fire_dt:
                capture_and_sync(json_path, data, tag, target_races, paid_races, do_push=do_push)
                done_tags.add(tag)

        for rn in race_nos:
            if rn in paid_races:
                continue
            pt = post_times[rn]
            if now >= pt + timedelta(minutes=3):
                if time.time() - last_payout_poll.get(rn, 0) >= 20:
                    last_payout_poll[rn] = time.time()
                    paid, reason = is_race_paid_out(race_date, venue, rn)
                    if not paid and now >= pt + timedelta(minutes=16):
                        paid, reason = True, "TIMEOUT_FALLBACK_16M"
                    if paid:
                        paid_races.add(rn)
                        rem = [r for r in race_nos if r > rn]
                        tag = f"R{rn}_payout"
                        print(f"[{iso_hkt()}] Detected R{rn} payout ({reason}) -> capturing {rem or [rn]}", flush=True)
                        capture_and_sync(json_path, data, tag, rem if rem else [rn], paid_races, do_push=do_push)
                        done_tags.add(tag)

        time.sleep(5)

    print(f"[{iso_hkt()}] Finished! Paid races: {sorted(paid_races)} / {len(race_nos)}", flush=True)


if __name__ == "__main__":
    main()
