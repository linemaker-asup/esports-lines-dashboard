"""
Vercel Python Serverless Function: PrizePicks esports proxy.
Uses the partner API endpoint which does not require TLS impersonation.
Falls back to the main API with curl_cffi if the partner endpoint fails.
"""

from http.server import BaseHTTPRequestHandler
import json
import time
import urllib.request
import urllib.parse

PP_PARTNER_URL = "https://partner-api.prizepicks.com/projections"
PP_MAIN_URL = "https://api.prizepicks.com/projections"

GAME_NAME_MAP = {
    "LoL": "LOL",
    "League of Legends": "LOL",
    "LOL": "LOL",
    "CS2": "CS2",
    "Counter-Strike": "CS2",
    "Counter-Strike 2": "CS2",
    "DOTA2": "DOTA2",
    "Dota2": "DOTA2",
    "Dota 2": "DOTA2",
    "VAL": "VAL",
    "Valorant": "VAL",
    "COD": "COD",
    "Call of Duty": "COD",
    "R6": "R6",
    "Rainbow Six": "R6",
}

# In-memory cache (persists across warm Lambda invocations)
_cache = {"data": None, "time": 0}
CACHE_TTL = 300  # 5 minutes


def _parse_projections(data):
    """Parse JSON:API response into simplified line objects."""
    players_map = {}
    leagues_map = {}
    for item in data.get("included", []):
        item_type = item.get("type")
        if item_type == "new_player":
            attrs = item.get("attributes") or {}
            players_map[item["id"]] = {
                "name": attrs.get("display_name") or attrs.get("name") or "Unknown",
                "team": attrs.get("team", ""),
            }
        elif item_type == "league":
            name = (item.get("attributes") or {}).get("name", "")
            if name in GAME_NAME_MAP:
                leagues_map[item["id"]] = name

    lines = []
    for proj in data.get("data", []):
        attrs = proj.get("attributes") or {}
        rels = proj.get("relationships") or {}
        league_id = ((rels.get("league") or {}).get("data") or {}).get("id", "")
        league_name = leagues_map.get(str(league_id), "")
        game_name = GAME_NAME_MAP.get(league_name)
        if not game_name:
            continue
        line_score = attrs.get("line_score")
        if line_score is None:
            continue
        player_id = str(((rels.get("new_player") or {}).get("data") or {}).get("id", ""))
        player = players_map.get(player_id, {})
        lines.append({
            "platform": "PrizePicks",
            "game": game_name,
            "player": player.get("name", "Unknown"),
            "team": player.get("team", ""),
            "match": attrs.get("description", ""),
            "scheduled": attrs.get("start_time", ""),
            "stat": attrs.get("stat_type", ""),
            "line": float(line_score),
            "flash_sale_line": float(attrs["flash_sale_line_score"]) if attrs.get("flash_sale_line_score") else None,
            "is_promo": attrs.get("is_promo", False),
            "odds_type": attrs.get("odds_type", "standard"),
            "status": attrs.get("status", ""),
        })

    return lines, len(data.get("data", []))


def _fetch_via_partner():
    """Fetch from the partner API (no bot protection)."""
    params = urllib.parse.urlencode({
        "per_page": 250,
        "single_stat": "true",
        "game_mode": "pickem",
    })
    url = f"{PP_PARTNER_URL}?{params}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


def _fetch_via_curl_cffi():
    """Fallback: fetch from the main API with TLS impersonation."""
    from curl_cffi import requests as cffi_requests
    resp = cffi_requests.get(
        PP_MAIN_URL,
        params={
            "per_page": 250,
            "single_stat": "true",
            "game_mode": "pickem",
        },
        headers={
            "Accept": "application/json",
            "Referer": "https://app.prizepicks.com/",
            "Accept-Language": "en-US,en;q=0.9",
        },
        impersonate="chrome131",
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    return resp.json()


def fetch_prizepicks():
    errors = []

    # Primary: partner API (no bot protection)
    try:
        data = _fetch_via_partner()
        lines, total = _parse_projections(data)
        return {
            "lines": lines,
            "available": True,
            "source": "partner-api",
            "total_projections": total,
            "esports_count": len(lines),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    except Exception as e:
        errors.append(f"partner-api: {e}")

    # Fallback: main API with curl_cffi TLS impersonation
    try:
        data = _fetch_via_curl_cffi()
        lines, total = _parse_projections(data)
        return {
            "lines": lines,
            "available": True,
            "source": "api-curl_cffi",
            "total_projections": total,
            "esports_count": len(lines),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    except Exception as e:
        errors.append(f"curl_cffi: {e}")

    return {
        "error": "; ".join(errors),
        "lines": [],
        "available": False,
    }


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        now = time.time()

        # Serve cached if fresh
        if _cache["data"] and (now - _cache["time"]) < CACHE_TTL:
            result = _cache["data"]
        else:
            try:
                result = fetch_prizepicks()
                if result.get("available"):
                    _cache["data"] = result
                    _cache["time"] = now
            except Exception as e:
                result = {"error": str(e), "lines": [], "available": False}

        body = json.dumps(result).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
