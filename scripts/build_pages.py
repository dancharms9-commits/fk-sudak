"""Build Pages without writing generated data back to Git.

Published JSON is durable state; successful Actions artifacts add a checkpoint.
Restore failures stop publication. Parser failures publish new application code
with the restored football data. Both existing parsers run in a temporary folder.
"""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import requests

# Support both imports in tests and `python scripts/build_pages.py`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fetch_data import check_calendar_update, check_scorers_update, make_player_stats, retain_calendar_source_ids
from scripts import multi_club_sources, multi_club_schema, multi_club_rosters, multi_club_matches, cfu_sync
from update_player_stats import LEAGUE_URL, PROFILE_STAT_FIELDS

ROOT = Path(__file__).resolve().parents[1]
MAX_JSON = 5_000_000
STAT_FIELDS = (*PROFILE_STAT_FIELDS.values(), "profile_url", "photo_url", "photo_source_url")


class InvalidData(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvalidData(message)


def timestamp(data):
    value = datetime.fromisoformat(data["updated"].replace("Z", "+00:00"))
    require(value.tzinfo is not None, "updated must include a timezone")
    return value


def roster(data):
    names = []
    for members in data["squad"].values():
        require(isinstance(members, list), "Invalid squad group")
        for value in members:
            require(isinstance(value, str) and "|" in value, "Invalid squad entry")
            name, count = value.rsplit("|", 1)
            require(bool(name.strip()) and count.isdigit(), "Invalid player name/count")
            names.append(name)
    require(len(names) == len(set(names)), "Duplicate squad members")
    return set(names)


def identities(rows, field):
    require(isinstance(rows, list), f"Invalid list: {field}")
    require(all(isinstance(row, dict) and row.get(field) is not None for row in rows),
            f"Missing identity: {field}")
    ids = {str(row[field]) for row in rows}
    require(len(ids) == len(rows), f"Duplicate identity: {field}")
    return ids


def validate_player_stats(stats, names, previous=None):
    require(stats["season"] == 2026 and stats["source_url"] == LEAGUE_URL, "Wrong player statistics context")
    require(identities(stats["players"], "name") == names, "Player profiles differ from squad")
    player_ids = set()
    for player in stats["players"]:
        pid = multi_club_schema.source_id(player.get("profile_url"), "players")
        location = f'club.player_stats_2026[{pid or player["name"]}]'
        try:
            values = {field: player.get(legacy) for field, legacy in PROFILE_STAT_FIELDS.items()}
            multi_club_schema.season_stat_numbers(values)
            if player.get("stats_verified_at") is not None:
                multi_club_schema.stamp(player["stats_verified_at"])
            if pid:
                require(pid not in player_ids, "Duplicate Sudak player ID")
                player_ids.add(pid)
        except ValueError as exc:
            raise InvalidData(f'{location}: {exc}') from exc
    if previous is not None:
        players = {p["name"]: p for p in stats["players"]}
        for old in previous["players"]:
            for field in STAT_FIELDS:
                if old.get(field) is not None:
                    require(players.get(old["name"], {}).get(field) is not None,
                            f'club.player_stats_2026[{old["name"]}]: Lost confirmed player field: {field}')


def retain_player_stats(previous, squad):
    stats = copy.deepcopy(previous)
    players = {p["name"]: p for p in stats["players"]}
    # New squad entries can still be published with empty optional statistics.
    for player in make_player_stats(squad, {}, False)["players"]:
        if player["name"] not in players:
            stats["players"].append(player)
    for player in stats["players"]:
        player.update(stats_current=False, leaderboard_current=False)
        player.pop("leaderboard_stats", None)
    stats["verified"] = False
    if "fresh_players" in stats:
        stats["fresh_players"] = 0
    return stats


def validate(data, previous=None):
    """Reject incomplete responses, including plausible but truncated HTML parses."""
    section = 'root'
    try:
        require(isinstance(data, dict), "JSON must be an object")
        stamp = timestamp(data)
        require(stamp <= datetime.now(timezone.utc) + timedelta(minutes=5), "Future updated")
        section = 'club.table'
        table = data["table"]
        require(isinstance(table, list) and len(table) >= 5, "Incomplete standings")
        for row in table:
            require(isinstance(row, list) and len(row) >= 4 and isinstance(row[0], str)
                    and type(row[1]) is int and row[1] >= 0 and type(row[3]) is int
                    and re.fullmatch(r"\d+[-–]\d+", row[2]), "Invalid standings row")
        require(any(re.sub(r'[«»"\s]', '', r[0]).casefold() == "фксудак" for r in table),
                "Sudak missing from standings")
        for key, size in (("res", 6), ("next", 4), ("news", 4)):
            section = 'club.' + key
            require(isinstance(data[key], list), f"Invalid {key}")
            require(all(isinstance(r, list) and len(r) >= size for r in data[key]),
                    f"Invalid {key} row")
        section = 'club.res'
        require(len(data["res"]) >= 3, "Incomplete results")
        require(all(type(r[i]) is int and r[i] >= 0 for r in data["res"] for i in (2, 3)),
                "Invalid score")
        section = 'club.squad'
        require(isinstance(data["squad"], dict), "Invalid squad")
        names = roster(data)
        require(len(names) >= 10, "Incomplete squad")
        require(isinstance(data["coach"], str) and bool(data["coach"].strip()), "Missing coach")
        section = 'club.player_stats_2026'
        validate_player_stats(data["player_stats_2026"], names,
                              previous["player_stats_2026"] if previous is not None else None)
        section = 'club.match_details'
        details = data["match_details"]
        require(isinstance(details, dict), "Invalid match protocols")
        require(all(isinstance(v, dict) and v.get("status") in ("available", "unavailable")
                    for v in details.values()), "Invalid protocol status")
        for key, detail in details.items():
            section = f'club.match_details[{key}] source_id={detail.get("id")}'
            if detail["status"] == "available":
                require(detail.get("id") and detail.get("date") and detail.get("home")
                        and detail.get("away") and isinstance(detail.get("lineups"), dict)
                        and isinstance(detail.get("events"), list), "Incomplete protocol")
        section = 'championship.calendar'
        hub = data["championship"]
        require(hub["season"] == 2026, "Wrong championship season")
        calendar = hub["calendar"]
        require(len(identities(calendar["rounds"], "id")) >= 22, "Incomplete rounds")
        require(len(identities(calendar["teams"], "id")) >= 5, "Incomplete championship teams")
        require(bool(identities(calendar["matches"], "id")), "Empty championship calendar")
        check_calendar_update(calendar, previous['championship']['calendar'] if previous else None)
        section = 'championship.scorers'
        identities(hub["scorers"]["players"], "id")
        check_scorers_update(hub['scorers'], previous['championship']['scorers'] if previous else None)
        if previous is not None:
            section = 'club.retention'
            require(stamp >= timestamp(previous), "Older football data")
            require(roster(previous) <= names, "Lost published players")
            require(len(data["res"]) >= len(previous["res"]), "Lost published results")
            require(len(table) >= len(previous["table"]), "Lost standings teams")
            require(bool(data["news"]) or not previous["news"], "Lost news")
            for key, old in previous["match_details"].items():
                section = f'club.match_details[{key}] source_id={old.get("id")}'
                if old["status"] == "available":
                    successor = protocol_successor_key(data, previous, key, old)
                    new = details.get(successor, {})
                    require(new.get("status") == "available" and new.get("id") == old.get("id"),
                            "Lost published match protocol")
                    for field in ("venue", "time", "competition", "round", "lineups"):
                        if old.get(field):
                            require(bool(new.get(field)), f"Lost protocol field: {field}")
                    for field in ("goals", "events"):
                        if old.get(field):
                            require(isinstance(new.get(field), list) and len(new[field]) >= len(old[field]),
                                    f"Truncated protocol {field}")
                    if old.get("events_complete"):
                        require(new.get("events_complete") is True, "Incomplete protocol events")
            # Calendar history is durable; scorers is a bounded published list.
            # Both retention contracts were checked above, including cutoff
            # evidence for legitimate ranking turnover.
        section = 'platform'
        if "platform" in data:
            multi_club_schema.validate_platform(data["platform"],
                previous.get("platform") if previous is not None else None)
        elif previous is not None:
            require("platform" not in previous, "Lost platform block")
    except (KeyError, TypeError, AttributeError, IndexError, ValueError) as exc:
        raise InvalidData(f'{section}: {exc}') from exc
    return data


def read_json(raw):
    require(len(raw) <= MAX_JSON, "Oversized JSON")
    def invalid_constant(value):
        raise InvalidData(f"Invalid JSON number: {value}")
    return json.loads(raw, parse_constant=invalid_constant)


def decode_json(raw):
    return validate(read_json(raw))


def published_data(site_url, session=None):
    session = session or requests.Session()
    for attempt in range(3):
        try:
            response = session.get(site_url.rstrip("/") + "/data.json",
                                   params={"pages-refresh": time.time_ns()}, timeout=30,
                                   headers={"Cache-Control": "no-cache", "Accept": "application/json"})
            response.raise_for_status()
            return decode_json(response.content)
        except (requests.RequestException, ValueError) as exc:
            if attempt == 2:
                raise RuntimeError("Cannot restore valid published data; site left unchanged") from exc
            time.sleep(2)


def successful_checkpoint(repository, token, session=None, include_cfu=False):
    """Read the newest successful production checkpoint, never a failed/PR run.

    API failures are fatal: ignoring a checkpoint could accept stale CDN data.
    No checkpoint (initial migration or retention expiry) is valid; Pages remains
    the durable source. Artifact creation order also handles old workflow reruns.
    """
    session = session or requests.Session()
    api = f"https://api.github.com/repos/{repository}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = api + "/actions/artifacts?per_page=100"
    while url:
        response = session.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        candidates = []
        for artifact in response.json()["artifacts"]:
            run = artifact.get("workflow_run", {})
            if (re.fullmatch(r"football-state-\d+-\d+", artifact["name"])
                    and not artifact["expired"] and run.get("head_branch") == "main"
                    and run.get("head_repository_id") == run.get("repository_id")):
                candidates.append(artifact)
        for artifact in sorted(candidates, key=lambda a: a["created_at"], reverse=True):
            run_id = artifact["workflow_run"]["id"]
            result = session.get(api + f"/actions/runs/{run_id}", headers=headers, timeout=30)
            result.raise_for_status()
            run = result.json()
            if (run["conclusion"] != "success" or run["status"] != "completed"
                    or run["event"] not in ("push", "schedule", "workflow_dispatch")
                    or run["path"] != ".github/workflows/update.yml"):
                continue
            result = session.get(api + f'/actions/artifacts/{artifact["id"]}/zip',
                                 headers=headers, timeout=60)
            result.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
                entries = [n for n in archive.namelist() if n.split("/")[-1] == "data.json"]
                require(len(entries) == 1, "Checkpoint has no unique data.json")
                require(archive.getinfo(entries[0]).file_size <= MAX_JSON, "Oversized checkpoint")
                data = decode_json(archive.read(entries[0]))
                if not include_cfu:
                    return data
                states = [n for n in archive.namelist() if n.split('/')[-1] == cfu_sync.PUBLIC_STATE]
                require(len(states) <= 1, 'Ambiguous CFU checkpoint')
                cfu = None
                if states:
                    require(archive.getinfo(states[0]).file_size <= MAX_JSON, 'Oversized CFU checkpoint')
                    cfu = cfu_sync.validate_state(json.loads(archive.read(states[0])))
                return data, cfu
        url = response.links.get("next", {}).get("url")
    return (None, None) if include_cfu else None


def football_revision(data):
    # Enrichment advances the publication revision, not the legacy football core.
    p = data.get('platform')
    return multi_club_schema.stamp(p['sourceUpdatedAt']) if p else timestamp(data)


def choose_baseline(seed, live, checkpoint=None):
    candidates = [validate(d) for d in (seed, live, checkpoint) if d is not None]
    core = max(candidates, key=lambda d: (football_revision(d), timestamp(d)))
    baseline = copy.deepcopy(core)
    for candidate in candidates:
        # Migrate snapshots that already lost a technical match URL when its
        # teaser rotated. An existing conflicting ID is never overwritten.
        retain_calendar_source_ids(baseline['championship']['calendar'], candidate['championship']['calendar'])
    baseline["updated"] = max(candidates, key=timestamp)["updated"]
    # Old production JSON remains valid during rollout. Carry its newest known
    # optional platform forward rather than discarding it for a newer legacy root.
    platforms = [d for d in candidates if "platform" in d]
    if platforms:
        # A standings-only refresh can share the same sourceUpdatedAt with the
        # seed. Its enclosing publication revision breaks that tie; seed order
        # must not roll back an already published extension.
        newest = max(platforms, key=lambda d: (
            multi_club_schema.stamp(d["platform"]["sourceUpdatedAt"]), timestamp(d)))
        baseline["platform"] = copy.deepcopy(newest["platform"])
        for candidate in platforms:
            if candidate is newest:
                continue
            baseline["platform"] = multi_club_rosters.merge_roster_enrichment(baseline["platform"], candidate["platform"])
            baseline["platform"] = multi_club_matches.merge_protocols(baseline["platform"], candidate["platform"])
        if "platform" not in core:
            baseline["platform"] = multi_club_sources.project_snapshot(
                baseline, baseline["platform"], source_updated_at=football_revision(core).isoformat())
    for previous in candidates:
        validate(baseline, previous)
    return copy.deepcopy(baseline)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False) + "\n", encoding="utf-8")


def warning(section, exc, retained):
    message = f'{section}: {type(exc).__name__}: {exc}; using last-good {retained}'
    # Keep source/exception text inside one Actions annotation.
    message = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    print(f'::warning::{message}')


def refresh_summary(previous, data):
    changed = [key for key in data if data[key] != previous.get(key)]
    kept = [key for key in data if data[key] == previous.get(key)]
    print(f'RFFK snapshot: updated sections={changed}; retained sections={kept}; revision={data["updated"]}')
    old = {m['id']: m for m in previous['championship']['calendar']['matches']}
    fields = ('source_id', 'date', 'time', 'status', 'home_score', 'away_score')
    for m in data['championship']['calendar']['matches']:
        if any(m.get(f) != old.get(m['id'], {}).get(f) for f in fields):
            print(f'RFFK championship.calendar: match_id={m["id"]} source_id={m["source_id"]} '
                  f'date={m["date"]} status={m["status"]} score={m["home_score"]}:{m["away_score"]}')
    for name in ('calendar', 'scorers'):
        value = data['championship'][name]
        if value.get('stale'):
            print(f'::warning::championship.{name}: last-good section retained; lastVerifiedAt={value.get("updated")}')
    print(f'RFFK championship.calendar: lastVerifiedAt={data["championship"]["calendar"].get("updated")}; '
          f'previousLastVerifiedAt={previous["championship"]["calendar"].get("updated")}')


def protocol_successor_key(candidate, previous, key, old):
    """Resolve a renamed legacy key only using a unique, confirmed source ID.

    Club names are display labels. The official season match ID, team IDs,
    date, result and home/away orientation must still identify the same match.
    """
    details = candidate["match_details"]
    source_id = old.get("id")
    if not isinstance(source_id, str) or not source_id.isdigit():
        return None
    matching = [(k, v) for k, v in details.items()
                if isinstance(v, dict) and v.get("id") == source_id]
    if key in details:
        # Same-key missing IDs are handled by the existing recovery path.
        if any(k != key for k, _ in matching):
            return None
        return key
    if len(matching) != 1:
        return None
    new_key, fresh = matching[0]
    fields = ("id", "source_url", "date", "home_score", "away_score")
    if any(fresh.get(f) != old.get(f) for f in fields):
        return None
    if old.get("source_url") != f"https://rffk-roo.ru/matches/{source_id}/":
        return None

    def club_label(value):
        return re.sub(r"^фк\s+", "", re.sub(r'[«»"“”]', "", str(value or "")).strip().casefold()).strip()

    if any(not club_label(old.get(f)) or club_label(old.get(f)) != club_label(fresh.get(f))
           for f in ("home", "away")):
        return None

    def official_match(snapshot):
        rows = [m for m in snapshot["championship"]["calendar"]["matches"]
                if m.get("source_id") == source_id]
        if len(rows) != 1:
            return None
        return rows[0]

    before, after = official_match(previous), official_match(candidate)
    if not before or not after or before.get("status") != "finished":
        return None
    stable = ("id", "round_id", "home_id", "away_id", "source_id",
              "source_url", "date", "status", "home_score", "away_score")
    if any(before.get(f) != after.get(f) for f in stable):
        return None
    if any(after.get(f) != old.get(f) for f in ("date", "home_score", "away_score", "source_url")):
        return None
    if "141" not in (after.get("home_id"), after.get("away_id")):
        return None
    home = after["home_id"] == "141"
    orientation = "дома" if home else "в гостях"
    score = [old["home_score"], old["away_score"]]
    if not home:
        score.reverse()
    for snapshot, legacy_key, detail in ((previous, key, old), (candidate, new_key, fresh)):
        rows = [r for r in snapshot["res"] if isinstance(r, list) and len(r) >= 6
                and f"2026|{r[0]}|{r[1]}|{r[5]}" == legacy_key]
        if len(rows) != 1:
            return None
        row = rows[0]
        if (row[5] != orientation or row[2:4] != score
                or club_label(row[1]) != club_label(detail.get("away" if home else "home"))):
            return None
    if key.split("|")[1] != new_key.split("|")[1]:
        return None
    return new_key


def retain_confirmed_match_protocols(candidate, previous):
    """Restore a verified protocol when the optional source response loses it.

    Never combine two matches: the match key, score, teams and any fresh
    official identity must agree with the previously confirmed result.
    """
    details = candidate.get("match_details")
    previous_details = previous.get("match_details", {})
    if not isinstance(details, dict) or not isinstance(previous_details, dict):
        return

    def result_rows(snapshot):
        return {
            f"2026|{row[0]}|{row[1]}|{row[5]}": row
            for row in snapshot.get("res", [])
            if isinstance(row, list) and len(row) >= 6
        }

    def normalized(name):
        return "".join(c for c in str(name or "").casefold() if c.isalnum())

    old_results = result_rows(previous)
    new_results = result_rows(candidate)

    for key, old in previous_details.items():
        if not isinstance(old, dict) or old.get("status") != "available":
            continue
        successor = protocol_successor_key(candidate, previous, key, old)
        if successor is None and key not in details and key in new_results:
            # Missing optional record at the unchanged legacy key: retain only
            # if no conflicting copy of the official ID exists elsewhere.
            if any(isinstance(v, dict) and v.get("id") == old.get("id")
                   for v in details.values()):
                continue
            successor = key
        if successor is None:
            continue
        renamed = successor != key
        before, current = old_results.get(key), new_results.get(successor)
        if before is None or current is None or current[2:4] != before[2:4]:
            continue
        if current[5] not in ("дома", "в гостях"):
            continue
        home_match = current[5] == "дома"
        opponent = old.get("away" if home_match else "home")
        our_team = old.get("home" if home_match else "away")
        if not renamed and normalized(opponent) != normalized(current[1]):
            continue
        if normalized(our_team) != "фксудак":
            continue
        expected_score = ((current[2], current[3]) if home_match
                          else (current[3], current[2]))
        if (old.get("home_score"), old.get("away_score")) != expected_score:
            continue

        fresh = details.get(successor, {})
        if not isinstance(fresh, dict):
            continue
        # When the official site supplies a different ID or match identity,
        # do not silently restore: the regular validator must reject it.
        identity = ("id", "source_url", "date", "home", "away",
                    "home_score", "away_score")
        if any(fresh.get(field) not in (None, "", old.get(field))
               for field in identity if not renamed or field not in ("home", "away")):
            continue
        if any(other_key != successor and isinstance(value, dict)
               and value.get("id") == old.get("id")
               for other_key, value in details.items()):
            continue

        missing_field = any(old.get(field) and not fresh.get(field)
                            for field in ("venue", "time", "competition", "round", "lineups"))
        truncated_list = any(old.get(field) and
                             (not isinstance(fresh.get(field), list)
                              or len(fresh[field]) < len(old[field]))
                             for field in ("goals", "events"))
        incomplete = (old.get("events_complete") is True
                      and fresh.get("events_complete") is not True)
        if (fresh.get("status") != "available"
                or missing_field or truncated_list or incomplete):
            retained = copy.deepcopy(old)
            if renamed:
                # Only display labels change; keep the entire verified payload.
                retained.update(home=fresh["home"], away=fresh["away"])
            details[successor] = retained
            for match in candidate["championship"]["calendar"]["matches"]:
                if (match.get("source_id") == old.get("id")
                        and match.get("date") == old.get("date")
                        and [match.get("home_score"), match.get("away_score")] ==
                            [old.get("home_score"), old.get("away_score")]):
                    match["club_match_key"] = successor
            print(f"RFFK: retained confirmed historical protocol "
                  f"source_id={old.get('id')} key={successor}")


def refresh(baseline, work, runner=subprocess.run, platform_loader=None, roster_loader=None, match_loader=None):
    """Run existing parsers in isolation; promote only validated snapshots."""
    accepted = copy.deepcopy(baseline)
    core_revision = football_revision(baseline)
    for script in ("fetch_data.py", "update_player_stats.py"):
        write_json(work / "data.json", accepted)
        # Never let main's old cache override statistics from the previous run.
        write_json(work / "player_stats_cache_2026.json", accepted["player_stats_2026"])
        try:
            runner([sys.executable, str(ROOT / script)], cwd=work, check=True, timeout=480)
            candidate = read_json((work / "data.json").read_bytes())
            require(isinstance(candidate, dict), "JSON must be an object")
            # Existing fetch_data intentionally reconstructs the old root object.
            # Restore only a missing extension, then validate before promotion.
            if "platform" not in candidate and "platform" in accepted:
                candidate["platform"] = copy.deepcopy(accepted["platform"])
            # fetch_data uses minute precision; our deployed revision uses
            # seconds. A second manual run in that same minute is still fresh.
            if candidate == accepted:
                continue
            old_stamp, new_stamp = timestamp(accepted), timestamp(candidate)
            require(new_stamp >= core_revision.replace(second=0, microsecond=0), "Older legacy football snapshot")
            next_core_revision = max(core_revision, new_stamp)
            if new_stamp < old_stamp:
                candidate["updated"] = accepted["updated"]
            names = roster(candidate)
            previous_stats = accepted["player_stats_2026"]
            try:
                validate_player_stats(candidate["player_stats_2026"], names, previous_stats)
            except (KeyError, TypeError, ValueError) as exc:
                warning(f'{script} player statistics', exc,
                        f'player statistics stats_as_of={previous_stats.get("stats_as_of")}')
                candidate["player_stats_2026"] = retain_player_stats(previous_stats, candidate["squad"])
            # Reject complete protocol loss before optional recovery.
            require(candidate.get("match_details") != {} or not accepted.get("match_details"),
                    "Empty match_details would discard all previous protocols")
            retain_confirmed_match_protocols(candidate, accepted)
            if "platform" in candidate:
                # Validate one coherent snapshot, rather than accepting new
                # legacy matches with the previous platform until a later step.
                candidate['platform'] = multi_club_sources.project_snapshot(
                    candidate, accepted.get('platform'), source_updated_at=next_core_revision.isoformat())
            validate(candidate, accepted)
            accepted = candidate
            core_revision = next_core_revision
        except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError) as exc:
            warning(script, exc, f'football data revision={accepted["updated"]}; '
                    f'calendar lastVerifiedAt={accepted["championship"]["calendar"].get("updated")}')
    if platform_loader is not None or accepted != baseline or "platform" not in accepted:
        try:
            accepted["platform"] = multi_club_sources.update_platform(
                accepted, previous=accepted.get("platform"), loader=platform_loader,
                source_updated_at=core_revision.isoformat())
        except (ValueError, TypeError, KeyError) as exc:
            warning('platform', exc, 'extension')
    if roster_loader is not None:
        try:
            accepted['platform'], _ = multi_club_rosters.sync_platform(accepted['platform'], roster_loader)
        except (ValueError, TypeError, KeyError) as exc:
            warning('club-rosters', exc, 'extension')
    if match_loader is not None:
        try:
            accepted['platform'], _ = multi_club_matches.sync_platform(accepted['platform'], match_loader)
        except (ValueError, TypeError, KeyError) as exc:
            warning('match-protocols', exc, 'extension')
    # Enrichment can change without fetch_data advancing its minute timestamp.
    # Every changed payload needs a newer revision for already-open PWA clients.
    if accepted != baseline:
        accepted["updated"] = max(datetime.now(timezone.utc), timestamp(baseline) + timedelta(seconds=1)).isoformat(timespec="seconds")
    validate(accepted, baseline)
    refresh_summary(baseline, accepted)
    return accepted


def stage_site(source, output, data, cfu=None):
    require(not output.exists(), "Output directory already exists")
    output.mkdir(parents=True)
    # Preserve application assets and future static files, exclude build tools.
    excluded = {"tests", "scripts", "docs", "__pycache__", "node_modules", "_site", "_state"}
    for item in source.iterdir():
        if item.name.startswith(".") or item.name in excluded or item.suffix in (".py", ".md", ".txt"):
            continue
        if item.name in ("data.json", "player_stats_cache_2026.json"):
            continue
        target = output / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)
    write_json(output / "data.json", data)
    if cfu is not None or all((source / name).exists() for name in (cfu_sync.CALENDAR_FILE, cfu_sync.DETAILS_FILE)):
        cfu_sync.stage(output, cfu if cfu is not None else cfu_sync.seed_state(source))
    (output / ".nojekyll").touch()
    for name in ("index.html", "sw.js", "manifest.json", "icon-192.png", "icon-512.png"):
        require((output / name).is_file(), f"Missing PWA asset: {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-url", required=True)
    parser.add_argument("--output", type=Path, default=Path("_site"))
    parser.add_argument('--force-cfu', action='store_true', default=os.environ.get('CFU_FORCE') == 'true',
                        help='One explicit manual CFU check outside matchday slots')
    args = parser.parse_args()
    cfu_sync.require_current_workflow(ROOT, os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'],
                                       os.environ.get('GITHUB_WORKFLOW_SHA'))
    seed = decode_json((ROOT / "data.json").read_bytes())
    live = published_data(args.site_url)
    checkpoint, cfu_checkpoint = successful_checkpoint(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"], include_cfu=True)
    baseline = choose_baseline(seed, live, checkpoint)
    cfu_baseline = cfu_sync.choose_state(cfu_sync.seed_state(ROOT),
                                         cfu_sync.published_state(args.site_url), cfu_checkpoint)
    with tempfile.TemporaryDirectory(prefix="sudak-pages-") as directory:
        data = refresh(baseline, Path(directory), platform_loader=multi_club_sources.fetch_season,
                       roster_loader=multi_club_rosters.NetworkLoader(),
                       match_loader=multi_club_matches.NetworkLoader())
    cfu = cfu_sync.refresh(cfu_baseline, rosters=json.loads((ROOT / 'cfu-premier-rosters-2026.json').read_text()),
                           force=args.force_cfu)
    stage_site(ROOT, args.output, data, cfu=cfu)
    state = ROOT / "_state"
    state.mkdir(exist_ok=True)
    write_json(state / "player_stats_cache_2026.json", data["player_stats_2026"])
    print(f'Pages ready: updated={data["updated"]}, players={len(roster(data))}, '
          f'protocols={len(data["match_details"])}, rounds={len(data["championship"]["calendar"]["rounds"])}')


if __name__ == "__main__":
    main()
