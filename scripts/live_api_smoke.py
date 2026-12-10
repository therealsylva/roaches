#!/usr/bin/env python3
"""Exercise the same signed provider surface used by the Android client."""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET


HOSTS = (
    "https://api6.aoneroom.com",
    "https://api5.aoneroom.com",
    "https://api4.aoneroom.com",
    "https://api4sg.aoneroom.com",
    "https://api3.aoneroom.com",
    "https://api6sg.aoneroom.com",
    "https://api.inmoviebox.com",
)
SPORTS_HOST = "https://h5-sport-api.aoneroom.com"
SECRET = "76iRl07s0xSN9jqmEWAt79EBJZulIQIsV64FZr2O"
VERSION_NAME = "4.0.01.0813.03"
VERSION_CODE = 50_020_121
USER_AGENT = (
    f"com.community.oneroom/{VERSION_CODE} (Linux; U; Android 13; en_US; "
    "23078RKD5C; Build/TQ2A.230405.003; Cronet/135.0.7012.3)"
)
IDENTITY = str(uuid.uuid4())
IDENTITY_HASH = hashlib.sha256(IDENTITY.encode()).digest()
FORWARDED_IP = f"103.241.{IDENTITY_HASH[0] % 253 + 1}.{IDENTITY_HASH[1] % 253 + 1}"


def md5_hex(value: bytes) -> str:
    return hashlib.md5(value, usedforsecurity=False).hexdigest()


def signed_headers(method: str, url: str, body: bytes | None, token: str | None) -> dict[str, str]:
    timestamp = int(time.time() * 1000)
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    # MovieBox signs decoded query values, including nested failUrl parameters.
    # Match RequestSigner.kt and upstream crypto.rs; re-encoding breaks recovery.
    sorted_query = "&".join(f"{key}={value}" for key, value in sorted(query, key=lambda pair: pair[0]))
    canonical_url = parsed.path + (f"?{sorted_query}" if sorted_query else "")
    limited = (body or b"")[:102_400]
    canonical = "\n".join(
        (
            method,
            "application/json",
            "application/json",
            str(len(body)) if body is not None else "",
            str(timestamp),
            md5_hex(limited) if body is not None else "",
            canonical_url,
        )
    )
    key = base64.b64decode(SECRET + "=" * ((4 - len(SECRET) % 4) % 4))
    signature = base64.b64encode(hmac.new(key, canonical.encode(), hashlib.md5).digest()).decode()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Client-Token": f"{timestamp},{md5_hex(str(timestamp)[::-1].encode())}",
        "X-Tr-Signature": f"{timestamp}|2|{signature}",
        "X-Client-Status": "0",
        "X-Forwarded-For": FORWARDED_IP,
        "X-Client-Info": json.dumps(
            {
                "package_name": "com.community.oneroom",
                "version_name": VERSION_NAME,
                "version_code": VERSION_CODE,
                "os": "android",
                "os_version": "13",
                "install_ch": "ps",
                "device_id": IDENTITY.replace("-", ""),
                "install_store": "ps",
                "gaid": IDENTITY,
                "brand": "Redmi",
                "model": "23078RKD5C",
                "system_language": "en",
                "net": "NETWORK_WIFI",
                "region": "US",
                "timezone": "America/New_York",
        "sp_code": "40401",
                "X-Play-Mode": "2",
            },
            separators=(",", ":"),
        ),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def resolve_dash_manifest(sign_cookie: str) -> str | None:
    for part in sign_cookie.split(";"):
        part = part.strip()
        try:
            if part.startswith("Edge-Cache-Cookie=") and "urlprefix=" in part:
                encoded = part.split("urlprefix=", 1)[1].split(":", 1)[0]
                resource = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
            elif part.startswith("CloudFront-Policy="):
                encoded = part.split("=", 1)[1].translate(str.maketrans("-_~", "+=/"))
                policy = json.loads(base64.b64decode(encoded + "=" * (-len(encoded) % 4)))
                resource = policy["Statement"][0]["Resource"]
            else:
                continue
            parsed = urllib.parse.urlsplit(resource)
            if safe_media_url(resource) and "/dash/" in parsed.path and not parsed.query and not parsed.fragment:
                return resource.rstrip("*/") + "/index.mpd"
        except (ValueError, KeyError, IndexError, UnicodeError):
            continue
    return None


def is_notice_url(url: str) -> bool:
    return any(marker in url.lower() for marker in (
        "macdn.aoneroom.com/other/", "/notice.mp4", "1c7de0bd", "9a0461bc", "b164fbfb",
    ))


def safe_media_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and not parsed.username and not parsed.password and not is_notice_url(url))
    except ValueError:
        return False


def unwrap_data(payload):
    for _ in range(4):
        if not isinstance(payload, dict) or payload.get("data") is None:
            break
        payload = payload["data"]
    return payload


def resource_rows(payload) -> list[dict]:
    payload = unwrap_data(payload)
    rows = payload if isinstance(payload, list) else payload.get("list", []) if isinstance(payload, dict) else []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def matches_target(row: dict, subject_id: str, season: int, episode: int) -> bool:
    if row.get("subjectId") is not None and str(row["subjectId"]) != subject_id:
        return False
    try:
        declared_season = int(row.get("se", row.get("season", 0 if season == 0 else -1)))
        declared_episode = int(row.get("ep", row.get("episode", 0 if episode == 0 else -1)))
    except (ValueError, TypeError):
        return False
    return declared_season == season and declared_episode == episode


def movie_detector_streams(details, subject_id: str) -> list[dict]:
    details = unwrap_data(details)
    if not isinstance(details, dict):
        return []
    detectors = details.get("resourceDetectors")
    if not isinstance(detectors, list):
        return []
    streams = []
    for detector in detectors:
        if not isinstance(detector, dict):
            continue
        rows = detector.get("resolutionList")
        if not isinstance(rows, list) or not rows:
            rows = [{"resourceLink": detector.get("downloadUrl"), "size": detector.get("firstSize")}]
        for row in rows:
            if not isinstance(row, dict) or not matches_target(row, subject_id, 0, 0):
                continue
            url = row.get("resourceLink") or row.get("url") or row.get("link")
            if isinstance(url, str) and safe_media_url(url):
                streams.append({**row, "url": url, "_direct_mp4": True})
    return streams


def resolve_playable_streams(subject_id: str, season: int, episode: int, token: str, details=None) -> list[dict]:
    if season == 0:
        detectors = movie_detector_streams(details, subject_id)
        if detectors:
            return detectors
    query = urllib.parse.urlencode({"subjectId": subject_id, "se": season, "ep": episode})
    try:
        payload, _ = request("GET", f"/wefeed-mobile-bff/subject-api/play-info/v2?{query}", token=token)
    except RuntimeError:
        payload = {}
    primary = []
    for stream in payload.get("streams", []) if isinstance(payload, dict) else []:
        url = resolve_dash_manifest(stream.get("signCookie", "")) or stream.get("url", "")
        if safe_media_url(url):
            primary.append({**stream, "url": url})
    if primary:
        return primary

    exact_query = urllib.parse.urlencode({
        "subjectId": subject_id, "page": 1, "perPage": 20, "all": 0,
        "startPosition": 1, "endPosition": 1, "pagerMode": 2, "resolution": 0,
        "se": season, "epFrom": episode, "epTo": episode, "isVip": "true",
    })
    attempted = set()
    for path in (f"/wefeed-mobile-bff/subject-api/resource/v2?{exact_query}",
                 f"/wefeed-mobile-bff/subject-api/resource?{query}&page=1&perPage=20"):
        try:
            payload, _ = request("GET", path, token=token)
        except RuntimeError:
            continue
        sources = []
        for original in resource_rows(payload):
            if not matches_target(original, subject_id, season, episode):
                continue
            url = original.get("resourceLink") or original.get("url") or ""
            if safe_media_url(url):
                sources.append({**original, "url": url, "_direct_mp4": True})
                continue
            resource_id = original.get("resourceId", original.get("id"))
            if resource_id is None or not url or not is_notice_url(url):
                continue
            resource_id = str(resource_id)
            if resource_id in attempted or len(attempted) >= 6:
                continue
            attempted.add(resource_id)
            recovery_query = urllib.parse.urlencode({
                "subjectId": subject_id, "resourceId": resource_id, "failUrl": url,
                "failCode": "404", "resourceNum": "0", "isVip": "true",
            })
            try:
                recovered, _ = request("GET", f"/wefeed-mobile-bff/subject-api/resource-position/v2?{recovery_query}", token=token)
            except RuntimeError:
                continue
            for candidate in resource_rows(recovered)[:4]:
                if str(candidate.get("resourceId", candidate.get("id"))) != resource_id:
                    continue
                if not matches_target(candidate, subject_id, season, episode):
                    continue
                link = candidate.get("resourceLink") or candidate.get("url") or ""
                if not safe_media_url(link):
                    continue
                source = {**original, **candidate, "url": link, "_direct_mp4": True}
                try:
                    validate_stream_delivery(source)
                except (RuntimeError, OSError):
                    continue
                sources.append(source)
                break
        if sources:
            return sources
    raise RuntimeError("provider returned no verified playable streams")


def validate_stream_delivery(stream: dict) -> int:
    """Confirm the CDN returns media rather than a forced-update payload."""
    declared_size = next(
        (
            int(stream[key])
            for key in ("size", "fileSize", "resourceSize")
            if str(stream.get(key, "")).isdigit()
        ),
        0,
    )
    cookie = "" if stream.get("_direct_mp4") else stream.get("signCookie", "")
    resource_link = resolve_dash_manifest(cookie) or stream.get("url") or stream.get("resourceLink")
    if not resource_link:
        raise RuntimeError("playable resource has no CDN link")
    if is_notice_url(resource_link):
        raise RuntimeError("provider returned a forced-update notice without a playable manifest")
    is_dash = urllib.parse.urlsplit(resource_link).path.endswith(".mpd")
    headers = {"User-Agent": USER_AGENT}
    if not stream.get("_direct_mp4"):
        headers["Referer"] = "https://sportslive.wine"
    if not is_dash:
        headers["Range"] = "bytes=0-65535"
    if cookie:
        headers["Cookie"] = cookie
    range_request = urllib.request.Request(
        resource_link,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(range_request, timeout=30) as response:
            if not safe_media_url(response.geturl()):
                raise RuntimeError("CDN redirected to an invalid media target")
            sample = response.read(1_048_577 if is_dash else 65_536)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"playable resource returned HTTP {error.code}") from error

    if is_dash:
        if len(sample) > 1_048_576:
            raise RuntimeError("DASH manifest exceeds smoke-test size limit")
        try:
            manifest = ET.fromstring(sample)
        except ET.ParseError as error:
            raise RuntimeError("CDN did not return a valid DASH manifest") from error
        if manifest.tag.rsplit("}", 1)[-1] != "MPD" or not manifest.findall(".//{*}Representation"):
            raise RuntimeError("DASH manifest has no playable representations")
        return declared_size

    media_signature = (
        sample.startswith(b"#EXTM3U")
        or sample.startswith(b"\x1a\x45\xdf\xa3")
        or sample.startswith(b"OggS")
        or sample[:1] == b"G"
        or b"ftyp" in sample[:32]
    )
    if not media_signature:
        raise RuntimeError(
            "CDN substituted the advertised stream "
            f"(declared={declared_size}, signature={sample[:8].hex()})"
        )
    return declared_size


def request(method: str, path: str, payload: dict | None = None, token: str | None = None):
    body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None
    failures = []
    for host in HOSTS:
        url = host + path
        request = urllib.request.Request(url, data=body, method=method)
        for name, value in signed_headers(method, url, body, token).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                user = response.headers.get("x-user")
                next_token = json.loads(user).get("token") if user else token
                decoded = json.load(response)
                return unwrap_data(decoded), next_token
        except urllib.error.HTTPError as error:
            failures.append(f"{urllib.parse.urlsplit(host).hostname}: HTTP {error.code}")
            if error.code == 429:
                time.sleep(0.4)
        except (OSError, ValueError) as error:
            failures.append(f"{urllib.parse.urlsplit(host).hostname}: {type(error).__name__}")
            last_error = error
    raise RuntimeError(f"all provider hosts failed ({'; '.join(failures)})") from None


def sports_request(path: str, query: dict[str, str | int]) -> dict:
    url = SPORTS_HOST + path + "?" + urllib.parse.urlencode(query)
    sports_call = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "callerSource": "node-frontend"},
    )
    with urllib.request.urlopen(sports_call, timeout=20) as response:
        payload = json.load(response)
    if payload.get("code") != 0:
        raise RuntimeError(f"sports provider rejected request: {payload.get('message', 'unknown error')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("sports provider returned no data")
    return data


def validate_sports_journey() -> tuple[str, str]:
    day_ms = 86_400_000
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - day_ms
    end_ms = now_ms + day_ms
    catalogue = sports_request(
        "/wefeed-h5api-bff/live/match-list-v3",
        {
            "status": 0,
            "matchType": "football",
            "startTime": start_ms,
            "endTime": end_ms,
        },
    )
    selected = next(
        (
            matches[0]
            for league in catalogue.get("list", [])
            if (matches := league.get("matchList", []))
        ),
        None,
    )
    if selected is None or not selected.get("id"):
        raise RuntimeError("sports provider returned no football fixtures")

    detail = sports_request(
        "/wefeed-h5api-bff/live/match-detail",
        {"id": selected["id"]},
    )
    teams = (detail.get("team1", {}).get("name"), detail.get("team2", {}).get("name"))
    if not all(teams) or detail.get("status") not in {"MatchNotStart", "MatchIng", "MatchEnded"}:
        raise RuntimeError("sports match detail is missing teams or status")
    if detail.get("status") == "MatchIng" and ".m3u8" not in detail.get("playPath", ""):
        raise RuntimeError("live sports match has no direct HLS stream")
    return "football", f"{teams[0]} vs {teams[1]}"


def primary_subjects(search: dict) -> list[dict]:
    groups = [
        group
        for group in search.get("results", [])
        if group.get("topicType", "SUBJECT").upper() == "SUBJECT"
        and group.get("subjects")
    ]
    primary = next(
        (
            group
            for group in groups
            if not group.get("moreTabId") or group.get("moreTabId", "").lower() == "movietv"
        ),
        groups[0] if groups else None,
    )
    if primary is None:
        raise RuntimeError("live search returned no primary title group")
    return primary["subjects"]


def main() -> int:
    sports_type, sports_title = validate_sports_journey()
    rails = (
        ("Popular", "All", "Hottest"),
        ("Latest", "All", "Latest"),
        ("Action", "Action", "Hottest"),
        ("Drama", "Drama", "Hottest"),
        ("Comedy", "Comedy", "Hottest"),
    )
    token = None
    clean_rails: dict[str, list[dict]] = {}
    for offset in range(0, len(rails), 2):
        batch = rails[offset : offset + 2]
        token_snapshot = token

        def fetch_rail(rail: tuple[str, str, str]):
            label, genre, sort = rail
            catalogue, next_token = request(
                "POST",
                "/wefeed-mobile-bff/subject-api/list",
                {
                    "tabId": 2,
                    "page": 1,
                    "perPage": 20,
                    "classify": "All",
                    "country": "United States",
                    "genre": genre,
                    "sort": sort,
                    "year": "All",
                },
                token_snapshot,
            )
            return label, catalogue, next_token

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(fetch_rail, batch))

        for label, catalogue, next_token in results:
            token = next_token or token
            clean_rails[label] = [
                item
                for item in catalogue.get("items", [])
                if int(item.get("subjectType", 0)) in (1, 2)
                and "india" not in item.get("countryName", "").lower()
                and "adult" not in item.get("genre", "").lower()
                and not any(marker in item.get("title", "").lower() for marker in ("india", "bollywood"))
                and (
                    not any(
                        marker in item.get("title", "").lower()
                        for marker in ("hindi", "tamil", "telugu", "malayalam", "kannada", "punjabi")
                    )
                    or any(
                        marker in item.get("language", "").lower()
                        for marker in ("english", "original")
                    )
                )
            ]
            if not clean_rails[label]:
                raise RuntimeError(f"structured {label} catalogue returned no clean title")

    if not token:
        _, token = request("GET", "/wefeed-mobile-bff/tab-operating?page=1&tabId=0&version=")
    toy_search, token = request(
        "POST",
        "/wefeed-mobile-bff/subject-api/search/v2",
        {"keyword": "toy", "page": 1, "perPage": 20, "subjectType": "All", "tabId": "All"},
        token,
    )
    toy_subjects = primary_subjects(toy_search)
    if not any(item.get("title", "").lower().startswith("toy story") for item in toy_subjects):
        raise RuntimeError("short-query search returned no Toy Story title")

    search, token = request(
        "POST",
        "/wefeed-mobile-bff/subject-api/search/v2",
        {"keyword": "Dune", "page": 1, "perPage": 20, "subjectType": "All", "tabId": "All"},
        token,
    )
    subjects = primary_subjects(search)
    dune = next(
        (
            item
            for item in subjects
            if item.get("subjectId") and item.get("title", "").lower() == "dune"
        ),
        next(
            (
                item
                for item in subjects
                if item.get("subjectId") and "dune" in item.get("title", "").lower()
            ),
            None,
        ),
    )
    if dune is None:
        raise RuntimeError("live search returned no Dune title")
    subject_id = urllib.parse.quote(dune["subjectId"])
    details, token = request("GET", f"/wefeed-mobile-bff/subject-api/get?subjectId={subject_id}", token=token)
    season, episode = 0, 0
    subject_type = int(details.get("subjectType", details.get("stype", 1)))
    if subject_type == 2:
        seasons, token = request(
            "GET",
            f"/wefeed-mobile-bff/subject-api/season-info?subjectId={subject_id}",
            token=token,
        )
        season_list = seasons.get("seasons", seasons.get("list", [])) if isinstance(seasons, dict) else seasons
        first_season = season_list[0] if season_list else {}
        season = int(first_season.get("se", first_season.get("season", 1)))
        episode = 1
    streams = resolve_playable_streams(str(dune["subjectId"]), season, episode, token, details)
    if not details.get("title") or not streams:
        raise RuntimeError("details or playable resources missing")

    qualities = sorted({int(res) for item in streams
        for res in str(item.get("resolutions", item.get("resolution", ""))).split(",")
        if res.strip().isdigit()}, reverse=True)
    delivered_size = validate_stream_delivery(streams[0])
    print(f"Movie playback verified for {details['title']!r}", flush=True)
    # Verify actual bytes for later seasons/episodes, not just distinct URL text.
    episode_urls = []
    for target_season, target_episode in ((1, 2), (2, 1)):
        try:
            sources = resolve_playable_streams("6207982430134357800", target_season, target_episode, token)
            validate_stream_delivery(sources[0])
        except (RuntimeError, OSError) as error:
            raise RuntimeError(f"Series playback failed for S{target_season:02}E{target_episode:02}: {error}") from error
        episode_urls.append(sources[0]["url"].split("?", 1)[0])
    if len(set(episode_urls)) != len(episode_urls):
        raise RuntimeError("different series episodes resolved to the same media file")
    print(
        f"LIVE_ANDROID_API_OK title={details['title']!r} streams={len(streams)} "
        f"qualities={qualities} bytes={delivered_size} "
        f"rails={','.join(f'{name}:{len(items)}' for name, items in clean_rails.items())} "
        f"sports={sports_type}:{sports_title!r}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
