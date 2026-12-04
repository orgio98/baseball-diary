"""Nightly updater for 야구다이어리 data.json (runs in GitHub Actions, no Claude needed).

Reads public pages of https://www.yagoonara.com (paths allowed by its robots.txt),
then updates data.json:
  1. 한화 regular-season games of the current year (box score, lineups, home runs ...)
  2. season records of every KBO player for the current year
  3. league standings for the current year

Usage:
  python3 tools/update.py                 update data.json in place
  python3 tools/update.py --year 2027     use another season year
  python3 tools/update.py --check 2026    rebuild that year's games and compare them
                                          with data.json (report only, writes nothing)
Exit codes: 0 = ok (data.json may be unchanged), 1 = site/parse failure.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_updates import apply_docs  # noqa: E402

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    sys.exit("update.py: needs beautifulsoup4 and lxml (pip install beautifulsoup4 lxml)")

BASE = "https://www.yagoonara.com"
UA = "baseball-diary-updater/1.0 (+https://github.com/orgio98/baseball-diary)"
DELAY = float(os.environ.get("DIARY_DELAY", "5"))  # seconds between requests; the site blocks fast crawling
KST = timezone(timedelta(hours=9))
HANWHA = 10
TEAM_CODE = {1: "SS", 2: "HT", 3: "LT", 4: "LG", 5: "OB", 6: "NC", 7: "SK", 8: "KT", 9: "WO", 10: "HH"}
POS = {"중": "중견", "좌": "좌익", "우": "우익", "一": "1루", "二": "2루", "三": "3루", "유": "유격",
       "포": "포수", "지": "지명", "투": "투수", "1": "1루", "2": "2루", "3": "3루"}
WALK_CODES = {"4구", "고4", "고의4구", "사구"}
BAT_COLS = ["타율", "경기", "타석", "타수", "득점", "안타", "2루타", "3루타", "홈런", "루타", "타점", "도루",
            "도루 실패", "볼넷", "몸에맞는공", "삼진", "병살", "장타율", "출루율", "OPS"]
PIT_COLS = ["평균자책", "경기", "승", "패", "세이브", "홀드", "이닝", "피안타", "피홈런", "볼넷", "몸에맞는공",
            "삼진", "실점", "자책", "WHIP"]
ROWS_PER_DOC = 50
MAX_GAMES = 8  # per run; a backlog is worked off over several nights

_last = [0.0]


class Blocked(RuntimeError):
    """The site refused us (403/429). Stop for today and try again tomorrow."""


def log(*a):
    print(*a, flush=True)


def fetch(path):
    wait = DELAY - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    url = BASE + path
    for attempt in range(3):
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as e:
            code = getattr(e, "code", None)
            if code in (403, 429):
                raise Blocked(f"fetch failed {url}: {e}")
            if code in (404, 410) or attempt == 2:
                raise RuntimeError(f"fetch failed {url}: {e}")
            time.sleep(10 * (attempt + 1))


# ---------- Next.js page payload helpers ----------

def payload(html):
    parts = []
    for c in re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", html, re.S):
        try:
            a = json.loads(c)
        except ValueError:
            continue
        if len(a) > 1 and isinstance(a[1], str):
            parts.append(a[1])
    return "".join(parts)


def objects(p, first_key):
    dec = json.JSONDecoder()
    out, i, pat = [], 0, '{"' + first_key + '":'
    while True:
        i = p.find(pat, i)
        if i < 0:
            return out
        try:
            obj, end = dec.raw_decode(p, i)
            out.append(obj)
            i = end
        except ValueError:
            i += 1


def find_key(p, key, need=None):
    """Smallest JSON object in p that holds `key` (and `need`, if given)."""
    dec = json.JSONDecoder()
    i = p.find('"' + key + '":')
    if i < 0:
        return None
    j = i
    for _ in range(20000):
        j = p.rfind("{", 0, j)
        if j < 0:
            return None
        try:
            obj, end = dec.raw_decode(p, j)
        except ValueError:
            continue
        if end > i and isinstance(obj, dict) and key in obj and (need is None or need in obj):
            return obj
    return None


# ---------- games ----------

def schedule_rows(year):
    p = payload(fetch(f"/teams/{HANWHA}/schedule"))
    rows = [r for r in objects(p, "gameId") if isinstance(r, dict) and "status" in r and "oppId" in r]
    return [r for r in rows if r.get("seriesType") == "regular" and str(r.get("date", "")).startswith(str(year))]


def doc_ids(rows):
    """docId for each schedule row: YYYYMMDD-AWAY-HOME-n (n = game number that day)."""
    ids, seen = {}, {}
    for r in sorted(rows, key=lambda r: (r["date"], r.get("time") or "", r["gameId"])):
        opp = TEAM_CODE.get(r["oppId"])
        if not opp:
            continue
        away, home = ("HH", opp) if not r["isHome"] else (opp, "HH")
        base = r["date"].replace("-", "") + f"-{away}-{home}-"
        seen[base] = seen.get(base, 0) + 1
        ids[r["gameId"]] = (base + str(seen[base]), away, home)
    return ids


def split_pa(cell):
    return [x.strip() for x in re.split(r"<br\s*/?>\s*/?|/", cell or "") if x.strip()]


def parse_etc(etc, label):
    for e in etc or []:
        if e.get("label") == label:
            return (e.get("value") or "").strip()
    return ""


def build_game(row, doc_id, away, home):
    p = payload(fetch(f"/schedule/{row['gameId']}"))
    g = find_key(p, "inning_scores", "home_team_id")
    if not g:
        raise RuntimeError(f"game {row['gameId']}: no game data")
    date = row["date"]
    time_ = (g.get("game_time") or row.get("time") or "")[:5]
    stadium = g.get("stadium") or row.get("stadium") or ""
    if g.get("status") == "cancelled":
        reason = g.get("note") if g.get("note") not in (None, "", "-") else "취소"
        return {"date": date, "time": time_, "stadium": stadium, "away": away, "home": home,
                "status": "canceled", "cancelReason": reason, "comment": "", "attended": False}
    if g.get("status") != "finished":
        return None
    box = find_key(p, "away_hitters", "home_pitchers") or {}
    summ = g.get("game_summary") or {}
    inn = sorted(g.get("inning_scores") or [], key=lambda x: x.get("inning", 0))

    def run(v):
        return v if isinstance(v, int) else "-"
    innings = {"away": [run(x.get("away")) for x in inn], "home": [run(x.get("home")) for x in inn]}

    def side(k):
        hitters = box.get(k + "_hitters") or []
        pitchers = box.get(k + "_pitchers") or []
        bat, lineup, starters = [], [], set()
        for h in hitters:
            bbh = sum(1 for c in h.get("inn") or [] for pa in split_pa(c) if pa in WALK_CODES)
            bat.append("|".join(str(x) for x in [h["name"], h.get("ab", 0), h.get("r", 0), h.get("h", 0), h.get("rbi", 0), bbh]))
            order = h.get("order")
            if isinstance(order, int) and 1 <= order <= 9 and order not in starters:
                starters.add(order)
                pos = POS.get((h.get("position") or "?")[0], (h.get("position") or "")[:2])
                lineup.append((order, f"{order} {pos} {h['name']}"))
        pit = ["|".join(str(x) for x in [q["name"], q.get("ip", "0"), q.get("ha", 0), q.get("r", 0), q.get("er", 0),
                                          q.get("bbhp", 0), q.get("so", 0)]) for q in pitchers]
        return bat, pit, [s for _, s in sorted(lineup)], hitters, pitchers

    a_bat, a_pit, a_lu, a_hit, a_pits = side("away")
    h_bat, h_pit, h_lu, h_hit, h_pits = side("home")

    dec = {"w": "", "l": "", "s": "", "h": []}
    for q in a_pits + h_pits:
        res = (q.get("result") or "").strip()
        if res.startswith("승"):
            dec["w"] = q["name"]
        elif res.startswith("패"):
            dec["l"] = q["name"]
        elif res.startswith("세"):
            dec["s"] = q["name"]
        elif res.startswith("홀"):
            dec["h"].append(q["name"])

    gw = parse_etc(box.get("etc"), "결승타")
    m = re.match(r"^([^(]+)\((.*)\)$", gw)
    gwrbi, gwnote = (m.group(1).strip(), m.group(2).strip()) if m else (gw, "")
    if gwrbi in ("없음", "-"):
        gwrbi, gwnote = "", ""

    homers, hrd = {"away": [], "home": []}, []
    a_names = {h["name"] for h in a_hit}
    h_names = {h["name"] for h in h_hit}
    a_pnames = {q["name"] for q in a_pits}
    # e.g. "채은성1호(4회1점 알칸타라) 장성우2호3호(3회4점 7회2점 문동주 강건우)"
    for m in re.finditer(r"(\S+?)((?:\d+호)+)\(([^)]*)\)", parse_etc(box.get("etc"), "홈런")):
        name, nos, inside = m.group(1), re.findall(r"(\d+)호", m.group(2)), m.group(3)
        hits = re.findall(r"(\d+)회(\d+)점", inside)
        pitchers = re.sub(r"\d+회\d+점", " ", inside).split()
        for i, no in enumerate(nos):
            inning, runs = hits[i] if i < len(hits) else ("", "")
            pitcher = pitchers[i] if i < len(pitchers) else ""
            if name in a_names and name not in h_names:
                team = "away"
            elif name in h_names and name not in a_names:
                team = "home"
            else:
                team = "home" if pitcher in a_pnames else "away"
            homers[team].append(name)
            hrd.append(f"{name}|{no}|{inning}|{runs}")

    notes = []
    if len(inn) > 9:
        notes.append(f"연장 {len(inn)}회")
    if g.get("away_score") == g.get("home_score"):
        notes.append("무승부")
    doc = {
        "date": date, "time": time_, "stadium": stadium, "away": away, "home": home, "status": "final",
        "awayScore": g.get("away_score"), "homeScore": g.get("home_score"),
        "note": " ".join(notes), "comment": "", "attended": False,
        "innings": innings,
        "hits": {"away": (summ.get("away") or {}).get("h"), "home": (summ.get("home") or {}).get("h")},
        "errors": {"away": (summ.get("away") or {}).get("e"), "home": (summ.get("home") or {}).get("e")},
        "walks": {"away": (summ.get("away") or {}).get("b"), "home": (summ.get("home") or {}).get("b")},
        "attendance": g.get("attendance"),
        "decision": dec, "gwrbi": gwrbi, "gwrbiNote": gwnote,
        "lineup": {"away": a_lu, "home": h_lu},
        "box": {"away": {"bat": a_bat, "pit": a_pit}, "home": {"bat": h_bat, "pit": h_pit}},
        "homers": homers, "hrd": hrd,
    }
    problems = verify(doc)
    if problems:
        doc["note"] = (doc["note"] + " · " if doc["note"] else "") + "검산 불일치 - 확인 필요"
        log(f"  ! {doc_id}: " + "; ".join(problems))
    return doc


def verify(doc):
    out = []
    for k, opp in (("away", "home"), ("home", "away")):
        score = doc[k + "Score"]
        runs = sum(x for x in doc["innings"][k] if isinstance(x, int))
        if runs != score:
            out.append(f"{k} innings {runs}≠{score}")
        bat = [r.split("|") for r in doc["box"][k]["bat"]]
        if bat and sum(int(c[2]) for c in bat) != score:
            out.append(f"{k} batter runs≠{score}")
        if bat and doc["walks"][k] is not None and sum(int(c[5]) for c in bat) != doc["walks"][k]:
            out.append(f"{k} walks {sum(int(c[5]) for c in bat)}≠{doc['walks'][k]}")
        pit = [r.split("|") for r in doc["box"][k]["pit"]]
        if pit and sum(int(c[3]) for c in pit) != doc[opp + "Score"]:
            out.append(f"{k} pitcher runs≠{doc[opp + 'Score']}")
    return out


def is_done(doc):
    if not doc:
        return False
    if doc.get("status") == "canceled":
        return True
    return doc.get("status") == "final" and bool((doc.get("innings") or {}).get("away"))


# ---------- season records ----------

def record_rows(kind, year):
    """Every player's season line, team by team (the league-wide list leaves out part-timers)."""
    rows = []
    for team_id in sorted(TEAM_CODE):
        rows += team_record_rows(kind, year, team_id)
    return rows


def team_record_rows(kind, year, team_id):
    cols = BAT_COLS if kind == "hitter" else PIT_COLS
    sort = "pa" if kind == "hitter" else "ip"
    rows = []
    for page in range(1, 6):
        html = fetch(f"/players/records/{kind}?year={year}&min=0&teamId={team_id}&sort={sort}&dir=desc&page={page}")
        t = BeautifulSoup(html, "lxml").find("table")
        if not t or not t.find("tbody"):
            break
        head = [th.get_text(" ", strip=True).replace("▼", "").replace("▲", "").strip() for th in t.find("thead").find_all("th")]
        idx = {h: i for i, h in enumerate(head)}
        missing = [c for c in ["선수명", "팀명"] + cols if c not in idx]
        if missing:
            raise RuntimeError(f"{kind} table: missing columns {missing}")
        trs = t.find("tbody").find_all("tr")
        if not trs:
            break
        for tr in trs:
            td = tr.find_all(["td", "th"])
            link = tr.find("a", href=re.compile(r"^/players/\d+"))
            pid = re.search(r"/players/(\d+)", link["href"]).group(1) if link else "-"
            vals = [td[idx[c]].get_text(" ", strip=True) or "-" for c in ["선수명", "팀명"] + cols]
            rows.append("|".join([pid] + vals))
        if len(trs) < 50:
            break
    return rows


def season_docs(year, data):
    docs = {}
    for kind, short in (("hitter", "bat"), ("pitcher", "pit")):
        rows = record_rows(kind, year)
        log(f"  season {short}: {len(rows)} players")
        if not rows:
            continue
        chunks = [rows[i:i + ROWS_PER_DOC] for i in range(0, len(rows), ROWS_PER_DOC)]
        for n, chunk in enumerate(chunks, 1):
            docs[f"{year}-{short}{n}"] = {"kind": short, "year": year, "rows": chunk}
        n = len(chunks) + 1
        while f"{year}-{short}{n}" in data.get("season", {}):  # clear leftovers from longer lists
            docs[f"{year}-{short}{n}"] = {"kind": short, "year": year, "rows": []}
            n += 1
    return docs


# ---------- standings ----------

def standings_doc(year, data):
    p = payload(fetch("/standings"))
    holder = find_key(p, "initialStandings")
    rows = [r for r in (holder or {}).get("initialStandings") or []
            if r.get("year") == year and r.get("game_type") == "regular" and r.get("team_id") in TEAM_CODE]
    if len(rows) != 10:
        log(f"  standings: {len(rows)} teams for {year}, skipped")
        return None
    base = dict((data.get("league") or {}).get("standings") or {})
    base.update({"label": f"{year} 정규시즌", "asOf": datetime.now(KST).strftime("%Y-%m-%d"),
                 "rows": [{"team": TEAM_CODE[r["team_id"]], "w": r["wins"], "d": r["draws"], "l": r["losses"]}
                          for r in sorted(rows, key=lambda r: r.get("rank_position") or 99)]})
    return base


# ---------- main ----------

def update(data_path, year, full=False):
    with open(data_path, encoding="utf-8") as f:
        data = json.load(f)
    games = data.get("games", {})
    rows = schedule_rows(year)
    played = [r for r in rows if r.get("status") in ("finished", "cancelled")]
    log(f"{year} 한화 정규시즌: 일정 {len(rows)}경기, 끝났거나 취소 {len(played)}경기")
    if not played:
        log("시즌 시작 전 — 바꿀 것이 없습니다.")
        return 0
    ids = doc_ids(rows)
    docs = {"games": {}, "season": {}, "league": {}}
    blocked = ""
    for r in sorted(played, key=lambda r: (r["date"], r["gameId"])):
        if r["gameId"] not in ids:
            continue
        doc_id, away, home = ids[r["gameId"]]
        old = games.get(doc_id)
        if is_done(old):
            continue
        if len(docs["games"]) >= MAX_GAMES:
            log(f"  하루 최대 {MAX_GAMES}경기까지만 — 나머지는 다음 실행에")
            break
        try:
            doc = build_game(r, doc_id, away, home)
        except Blocked as e:
            blocked = str(e)
            log("  사이트가 요청을 막음 — 오늘은 여기까지: " + blocked)
            break
        if not doc:
            continue
        if old:  # keep what the diary owner wrote
            for k in ("comment", "attended"):
                if old.get(k):
                    doc[k] = old[k]
            if old.get("note") and not doc.get("note"):
                doc["note"] = old["note"]
        docs["games"][doc_id] = doc
        log(f"  game {doc_id}: {doc['status']} {doc.get('awayScore', '')}:{doc.get('homeScore', '')}")
    st = None
    if (docs["games"] or full) and not blocked:
        try:
            st = standings_doc(year, data)
            if st:
                docs["league"]["standings"] = st
            docs["season"] = season_docs(year, data)
        except Blocked as e:
            blocked = str(e)
            log("  사이트가 요청을 막음 — 선수 기록은 다음 실행에: " + blocked)
            docs["season"] = {}
    counts = apply_docs(data, docs)
    if not any(counts.values()):
        log("새 기록 없음")
        return 0
    with open(data_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(data_path + ".tmp", data_path)
    log("data.json 갱신: " + " ".join(f"{k}={v}" for k, v in counts.items()))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### 야구다이어리 업데이트\n\n")
            for k, d in docs["games"].items():
                f.write(f"- {k}: {d['status']} {d.get('awayScore', '')}:{d.get('homeScore', '')} {d.get('note', '')}\n")
            f.write(f"- 선수 기록 문서 {len(docs['season'])}개, 순위 {'갱신' if st else '건너뜀'}\n")
            if blocked:
                f.write(f"- 사이트가 요청을 막아 일부는 다음 실행으로 미룸: {blocked}\n")
    return 0


def check(data_path, year, report_path, since="", limit=0):
    """Rebuild every 한화 game of `year` from the site and compare with data.json."""
    with open(data_path, encoding="utf-8") as f:
        data = json.load(f)
    rows = schedule_rows(year)
    ids = doc_ids(rows)
    report, ok, bad, missing = [], 0, 0, 0

    def norm_bat(doc, k):
        out = []
        bbs = (doc.get("bbs") or {}).get(k) or {}
        for r in doc["box"][k]["bat"]:
            c = r.split("|")
            bb = c[5] if len(c) > 5 else str(bbs.get(c[0], 0))
            out.append("|".join(c[:5] + [bb]))
        return out

    for r in sorted(rows, key=lambda r: (r["date"], r["gameId"])):
        if r.get("status") not in ("finished", "cancelled") or r["gameId"] not in ids or r["date"] < since:
            continue
        if limit and ok + bad + missing >= limit:
            break
        doc_id, away, home = ids[r["gameId"]]
        try:
            new = build_game(r, doc_id, away, home)
        except Exception as e:  # report and keep going
            bad += 1
            report.append(f"## {doc_id}\n- ERROR {type(e).__name__}: {e}")
            log(f"  ! {doc_id}: {type(e).__name__}: {e}")
            if isinstance(e, RuntimeError) and "fetch failed" in str(e):
                break
            continue
        old = data["games"].get(doc_id)
        if not old:
            missing += 1
            report.append(f"{doc_id}: not in data.json")
            continue
        diffs = []
        fields = ["status"] if new["status"] == "canceled" else [
            "status", "awayScore", "homeScore", "innings", "hits", "errors", "walks", "attendance",
            "decision", "gwrbi", "gwrbiNote", "lineup", "homers"]
        for f_ in fields:
            a, b = old.get(f_), new.get(f_)
            if f_ == "decision" and a and b:
                a = {**a, "h": sorted(a.get("h") or [])}
                b = {**b, "h": sorted(b.get("h") or [])}
            if f_ == "homers" and a and b:
                a = {k: sorted(v) for k, v in a.items()}
                b = {k: sorted(v) for k, v in b.items()}
            if a != b:
                diffs.append(f"{f_}: old={json.dumps(a, ensure_ascii=False)} new={json.dumps(b, ensure_ascii=False)}")
        if new["status"] == "final" and old.get("box"):
            for k in ("away", "home"):
                if norm_bat(old, k) != new["box"][k]["bat"]:
                    diffs.append(f"bat.{k}: old={norm_bat(old, k)} new={new['box'][k]['bat']}")
                if old["box"][k]["pit"] != new["box"][k]["pit"]:
                    diffs.append(f"pit.{k}: old={old['box'][k]['pit']} new={new['box'][k]['pit']}")
        if new.get("note") and "검산" in new["note"]:
            diffs.append("verify: " + "; ".join(verify(new)))
        if diffs:
            bad += 1
            report.append(f"## {doc_id}\n" + "\n".join("- " + d for d in diffs))
        else:
            ok += 1
    head = f"check {year}: same={ok} different={bad} missing={missing}"
    log(head)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(head + "\n\n" + "\n\n".join(report) + "\n")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data.json"))
    ap.add_argument("--year", type=int, default=datetime.now(KST).year)
    ap.add_argument("--check", type=int)
    ap.add_argument("--report", default="check-report.md")
    ap.add_argument("--full", action="store_true", help="refresh player records and standings even without new games")
    ap.add_argument("--from", dest="since", default="", help="--check: start at this date (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=0, help="--check: compare at most this many games")
    a = ap.parse_args()
    try:
        if a.check:
            return check(a.data, a.check, a.report, a.since, a.limit)
        return update(a.data, a.year, a.full)
    except (RuntimeError, ValueError) as e:
        log("오류: " + str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
