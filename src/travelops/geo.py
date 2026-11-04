"""Where a place is and which airports serve it. The agent must not guess an airport: a town such as Sibenik has
none of its own, and the right ones (Split, Zadar, Brac) follow from distance, not from the name."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

import airportsdata

from .net.client import Net

GEOCODER = "https://geocoding-api.open-meteo.com/v1/search"
# The geocoder's point for a town is GeoNames', and GeoNames puts some far from what a visitor calls the centre:
# Sarajevo 6 km west of the old town. OpenStreetMap's place node is put, by its own convention, on the central
# square or the town hall; Wikidata's coordinate (P625) follows Wikipedia's and is often rounded. So the centre is
# the place node whose `wikidata` tag is the town's item, else the item's coordinate, else the geocoder's point
# (docs/geo.md). The item is found by the GeoNames id the geocoder returns (P1566): no name is guessed.
WIKIDATA = "https://www.wikidata.org/w/api.php"
# OSMF's Nominatim (https://operations.osmfoundation.org/policies/nominatim/): one request a second at most, an
# identifying user agent, results cached, attribution. One request per town, kept for a month.
NOMINATIM = "https://nominatim.openstreetmap.org/search"
CENTRE_CREDIT = "centre of the place: OpenStreetMap place node via Nominatim; © OpenStreetMap contributors"
# A point farther than this from the geocoder's belongs to another place, not to a better centre of this one.
CENTRE_DRIFT_KM = 25
# FOSSGIS's public OSRM (https://routing.openstreetmap.de/about.html): one request a second at most, a real user
# agent, attribution. One request per trip, kept for a month, is well inside that.
ROUTING = "https://routing.openstreetmap.de/routed-car/table/v1/driving/"
AGENT = "travel-ops/0.1"
ROAD_CREDIT = "road distances: OSRM on OpenStreetMap data, routing.openstreetmap.de; © OpenStreetMap contributors"
_AIRPORTS = airportsdata.load("IATA")
# Airports airlines fly to, from OurAirports (scripts/update_airports.py): the table above also holds closed
# airports and air bases, which no search answers for.
SCHEDULED = frozenset(
    line.strip()
    for line in (Path(__file__).parent / "data" / "scheduled_airports.txt").read_text().splitlines()
    if line.strip() and not line.startswith("#")
)
FORMAL = re.compile(r"^(the |(republic|kingdom|state|commonwealth|principality|grand duchy) of (the )?)", re.I)


@dataclass(frozen=True)
class Place:
    name: str
    country: str
    country_code: str
    region: str | None
    lat: float
    lon: float
    geonames_id: int | None = field(default=None, compare=False)  # the geocoder's id, which is GeoNames'
    # What the place is: city, town, village, district, park, mountain, water, landmark, station, airport, area.
    kind: str = field(default="town", compare=False)
    population: int | None = field(default=None, compare=False)
    seat: bool = field(default=False, compare=False)  # a capital, or the seat of a province or of the level below
    area: str | None = field(default=None, compare=False)  # the division under the region (GeoNames' admin2)
    found_in: str = field(default="geonames", compare=False)  # or `openstreetmap`, through Nominatim
    importance: float | None = field(default=None, compare=False)  # OpenStreetMap's, from Wikipedia's links
    within: str | None = field(default=None, compare=False)  # what OpenStreetMap says it lies in
    bounds: tuple[float, float, float, float] | None = field(default=None, compare=False)  # south, north, west, east

    def label(self) -> str:
        """The place as a site's search box reads it: "Istanbul, Türkiye". The geocoder writes some countries in
        their formal style ("Republic of Türkiye"), which Booking does not recognise and answers with its home
        page."""
        return f"{self.name}, {FORMAL.sub('', self.country)}"

    def where(self) -> str:
        """What the place lies in, for a person to tell two of one name apart: "Mitte, Berlin, Germany"."""
        return self.within or ", ".join(x for x in (self.region, FORMAL.sub("", self.country)) if x)

    def contains(self, lat: float, lon: float) -> bool:
        if self.bounds is None:
            return False
        south, north, west, east = self.bounds
        return south <= lat <= north and west <= lon <= east


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p = math.pi / 180
    h = (
        0.5
        - math.cos((lat2 - lat1) * p) / 2
        + math.cos(lat1 * p) * math.cos(lat2 * p) * (1 - math.cos((lon2 - lon1) * p)) / 2
    )
    return 12742 * math.asin(math.sqrt(h))


# English names people write that differ from the geocoder's own, by ISO code.
COUNTRY_NAMES = {
    "turkey": "TR",
    "turkiye": "TR",
    "czechia": "CZ",
    "czech republic": "CZ",
    "russia": "RU",
    "usa": "US",
    "united states": "US",
    "united kingdom": "GB",
    "united states of america": "US",
    "america": "US",
    "uk": "GB",
    "great britain": "GB",
    "britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "south korea": "KR",
    "korea": "KR",
    "holland": "NL",
    "the netherlands": "NL",
    "macedonia": "MK",
    "bosnia": "BA",
    "ivory coast": "CI",
    "uae": "AE",
    "emirates": "AE",
    "vatican": "VA",
    "burma": "MM",
    "cape verde": "CV",
    "swaziland": "SZ",
    "east timor": "TL",
    "laos": "LA",
    "moldova": "MD",
    "iran": "IR",
    "syria": "SY",
    "vietnam": "VN",
}


def _folded(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c)).strip()


def in_country(place: Place, country: str) -> bool:
    """Whether a place is in the country a person named: its code, its name as the geocoder writes it or a word
    of it ("Türkiye" in "Republic of Türkiye"), or a common English name ("Turkey")."""
    wanted = _folded(country)
    code = place.country_code.lower()
    if code in (wanted, COUNTRY_NAMES.get(wanted, "").lower()):
        return True
    name = _folded(place.country)
    return wanted == name or (len(wanted) > 3 and (wanted in name.split() or wanted in name or name in wanted))


def same_country(asked: str, named: str) -> bool:
    """Whether a country a person wrote and one a site names are one: "Turkey" and "Türkiye", "UK" and "United
    Kingdom"."""
    a, b = _folded(asked), _folded(FORMAL.sub("", named))
    if not a or not b:
        return False
    if a == b or (len(a) > 3 and (a in b or b in a)):
        return True
    return bool(COUNTRY_NAMES.get(a)) and COUNTRY_NAMES.get(a) == COUNTRY_NAMES.get(b)


def in_region(place: Place, name: str) -> bool:
    """Whether a place lies in the region or the city a person named with it: "Madrid" for Community of Madrid,
    "Kent" for Kent County."""
    wanted = _folded(name)
    return len(wanted) > 3 and any(wanted in _folded(part) for part in (place.region, place.area, place.within) if part)


# GeoNames' feature codes (https://www.geonames.org/export/codes.html) for what is not a settlement.
SEATS = frozenset({"PPLC", "PPLA", "PPLA2"})
FEATURE_KINDS = {
    **dict.fromkeys(("PRK", "RES", "RESF", "RESN", "RESP", "RESV", "RESW", "AMUS", "GDN"), "park"),
    **dict.fromkeys(("MT", "MTS", "PK", "PKS", "HLL", "HLLS", "RDGE", "VLC", "CLF", "PASS"), "mountain"),
    **dict.fromkeys(("LK", "LKS", "LGN", "RSV", "BAY", "COVE"), "water"),
    **dict.fromkeys(("AIRP", "AIRF", "AIRH", "AIRB"), "airport"),
    **dict.fromkeys(("RSTN", "RSTP", "BUSTN", "MTRO"), "station"),
    "PPLX": "district",
}
CITY_POPULATION = 100_000


def kind_of_feature(code: str | None, population: int | None) -> str:
    if code in FEATURE_KINDS:
        return FEATURE_KINDS[code]
    if code and code.startswith("ADM"):
        return "area"
    if code and not code.startswith("PPL"):
        return "landmark"
    if (population or 0) >= CITY_POPULATION:
        return "city"
    if not code or code in SEATS or code == "PPLA3" or (population or 0) >= 1000:
        return "town"
    return "village"


def parse_places(payload: dict, country: str | None = None) -> list[Place]:
    """The geocoder's candidates, in its order. `country` narrows them: a country, or else a region or a city
    ("Trastevere, Rome")."""
    places = [
        Place(
            r["name"],
            r.get("country") or "",
            (r.get("country_code") or "").upper(),
            r.get("admin1"),
            float(r["latitude"]),
            float(r["longitude"]),
            r.get("id"),
            kind=kind_of_feature(r.get("feature_code"), r.get("population")),
            population=r.get("population"),
            seat=r.get("feature_code") in SEATS,
            area=r.get("admin2"),
        )
        for r in payload.get("results") or []
    ]
    if country:
        places = [p for p in places if in_country(p, country)] or [p for p in places if in_region(p, country)]
    return places


async def locate(net: Net, name: str, country: str | None = None, language: str = "en") -> list[Place]:
    """Candidates for a place name, the geocoder's best first. Names in Latin script; a country narrows them.
    `language` is the language of the names returned."""
    query = name.split(",")[0].strip()
    if country is None and "," in name:
        country = name.split(",", 1)[1].strip() or None
    response = await net.request(
        "geocoder",
        "GET",
        GEOCODER,
        cache_ttl=30 * 86400,
        params={"name": query, "count": 10, "language": language, "format": "json"},
    )
    return parse_places(response.json(), country)


def airports_near(lat: float, lon: float, radius_km: float = 100, limit: int = 6) -> list[dict]:
    """Airports with scheduled passenger flights, by distance. Which routes they have is not known here: a search
    tells."""
    found = []
    for code, airport in _AIRPORTS.items():
        if code not in SCHEDULED:
            continue
        km = distance_km(lat, lon, airport["lat"], airport["lon"])
        if km <= radius_km:
            found.append(
                {
                    "iata": code,
                    "name": airport["name"],
                    "city": airport["city"],
                    "country_code": airport["country"],
                    "km_straight": round(km),
                }
            )
    return sorted(found, key=lambda a: a["km_straight"])[:limit]


def place_json(place: Place) -> dict:
    found = asdict(place)
    return {name: found[name] for name in ("name", "country", "country_code", "region", "lat", "lon", "kind")}


def parse_item(payload: dict, place: Place) -> tuple[str, tuple[float, float] | None] | None:
    """The one Wikidata item with this GeoNames id: its id, and its primary coordinate on Earth when it has one
    near the place. Of several items with one id, the one that alone lies near the place answers (an id may also
    name an item without a coordinate); otherwise nothing rather than a guess."""
    pages = [p for p in (payload.get("query") or {}).get("pages") or [] if str(p.get("title", "")).startswith("Q")]

    def points(page):
        return [
            (float(c["lat"]), float(c["lon"]))
            for c in page.get("coordinates") or []
            if c.get("primary") and c.get("globe", "earth") == "earth"
        ]

    def near(page):
        return [p for p in points(page) if distance_km(place.lat, place.lon, *p) <= CENTRE_DRIFT_KM]

    if len(pages) > 1:
        pages = [page for page in pages if near(page)]
    if len(pages) != 1:
        return None
    (page,) = pages
    return page["title"], near(page)[0] if len(points(page)) == 1 and near(page) else None


def parse_place_node(payload: list, item: str, place: Place) -> tuple[float, float] | None:
    """The point of OpenStreetMap's place node for this Wikidata item, from Nominatim's answer. A boundary stands
    for its node only when Nominatim linked one (`linked_place`): else its point is the middle of its area."""
    for hit in payload if isinstance(payload, list) else []:
        tags = hit.get("extratags") or {}
        if tags.get("wikidata") != item or not (hit.get("category") == "place" or tags.get("linked_place")):
            continue
        point = (float(hit["lat"]), float(hit["lon"]))
        if distance_km(place.lat, place.lon, *point) <= CENTRE_DRIFT_KM:
            return point
    return None


def _answered(response) -> bool:
    return response.status == 200 and b'"error"' not in response.body[:200]


async def centre(net: Net, place: Place, nominatim: list | None = None) -> dict:
    """The centre of a place, to measure stays from, and `from` which source: `openstreetmap`, `wikidata`, or
    `geonames` (the geocoder's own point). Up to two requests, one after the other, each kept for a month; a
    failure costs only the better point. `nominatim` is an answer `find` already has, used instead of asking."""
    here = {"name": place.label(), "lat": place.lat, "lon": place.lon, "from": "geonames"}
    if place.geonames_id is None:
        return here
    month = 30 * 86400
    try:
        response = await net.request(
            "wikidata",
            "GET",
            WIKIDATA,
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": f"haswbstatement:P1566={place.geonames_id}",
                "gsrlimit": 2,
                "prop": "coordinates",
                "coprimary": "primary",
                "format": "json",
                "formatversion": 2,
            },
            headers={"user-agent": AGENT},
            cache_ttl=month,
            reuse_if=_answered,
            timeout=15,
        )
        found = parse_item(response.json(), place) if _answered(response) else None
    except Exception:  # the better point is a courtesy: the geocoder's still measures
        return here
    if found is None:
        return here
    item, point = found
    if point is not None:
        here = {**here, "lat": point[0], "lon": point[1], "from": "wikidata"}
    if nominatim is not None:
        node = parse_place_node(nominatim, item, place)
    else:
        try:
            response = await net.request(
                "nominatim",
                "GET",
                NOMINATIM,
                params={
                    "q": place.name,
                    "countrycodes": place.country_code.lower(),
                    "format": "jsonv2",
                    "limit": 5,
                    "extratags": 1,
                },
                headers={"user-agent": AGENT},
                cache_ttl=month,
                reuse_if=lambda r: r.status == 200,
                timeout=15,
            )
            node = parse_place_node(response.json(), item, place) if response.status == 200 else None
        except Exception:
            return here
    if node is None:
        return here
    return {**here, "lat": node[0], "lon": node[1], "from": "openstreetmap", "credit": CENTRE_CREDIT}


# What a hit of Nominatim is, from its OpenStreetMap category and type, and for a boundary its address type.
SETTLEMENTS = {
    "city": "city",
    "town": "town",
    "village": "village",
    "hamlet": "village",
    "isolated_dwelling": "village",
    **dict.fromkeys(("suburb", "quarter", "neighbourhood", "city_district", "borough", "city_block"), "district"),
}
PEAKS = frozenset({"peak", "volcano", "mountain_range", "ridge", "hill", "saddle", "cliff"})
WATERS = frozenset({"water", "bay", "strait", "wetland", "spring", "beach", "coastline"})
PARKS = frozenset({"park", "nature_reserve", "garden", "national_park", "protected_area"})


def kind_of_hit(hit: dict) -> str:
    category, kind = hit.get("category"), hit.get("type")
    if category == "place" or (category == "boundary" and kind == "administrative"):
        return SETTLEMENTS.get(kind if category == "place" else hit.get("addresstype"), "area")
    if kind in PARKS and category in ("boundary", "leisure"):
        return "park"
    if category == "natural":
        return "mountain" if kind in PEAKS else "water" if kind in WATERS else "landmark"
    if category == "waterway":
        return "water"
    if category in ("railway", "public_transport") or (category == "amenity" and kind == "bus_station"):
        return "station"
    if category == "aeroway":
        return "airport"
    return {"highway": "street", "landuse": "area"}.get(category, "landmark")


def parse_hits(payload: list) -> list[Place]:
    """Nominatim's answer as places, in its order (by importance). An area's point is the one Nominatim gives:
    its place node when it has one linked, else the middle of the area."""
    found = []
    for hit in payload if isinstance(payload, list) else []:
        try:
            lat, lon = float(hit["lat"]), float(hit["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        parts = [part.strip() for part in str(hit.get("display_name", "")).split(",") if part.strip()]
        inside = [part for part in parts[1:] if not re.fullmatch(r"[\d\s-]+", part)]  # postcodes say nothing
        address = hit.get("address") or {}
        try:
            south, north, west, east = (float(x) for x in hit.get("boundingbox") or ())
            bounds = (south, north, west, east)
        except (TypeError, ValueError):
            bounds = None
        found.append(
            Place(
                hit.get("name") or (parts[0] if parts else ""),
                address.get("country") or (inside[-1] if inside else ""),
                (address.get("country_code") or "").upper(),
                address.get("state") or address.get("province") or (inside[-2] if len(inside) > 1 else None),
                lat,
                lon,
                kind=kind_of_hit(hit),
                found_in="openstreetmap",
                importance=float(hit.get("importance") or 0),
                within=", ".join(inside[-3:]) or None,
                bounds=bounds,
            )
        )
    return [place for place in found if place.name]


# A place this far from another of its name is another place, not another point of the same one.
FAR_KM = 50
# Candidates nearer than this to the one chosen are the same place: its station, its district, its boundary.
SAME_PLACE_KM = 10
# A settlement this large, or ten times the size of any namesake far away, is what its name means.
TOWN_POPULATION = 5000
# OpenStreetMap's importance comes from Wikipedia's links: a village without an article scores about 0.15, a
# district or a mountain with one 0.35 and more.
NOTABLE = 0.3
NOT_TO_STAY_AT = frozenset({"station", "airport", "street"})
POINT_CREDIT = (
    "the point: OpenStreetMap via Nominatim (an area's place node, or its middle); © OpenStreetMap contributors"
)


def _bare(name: str) -> str:
    """A name without its generic word and its punctuation: "Quebec City" and "Zürich" as people write
    them."""
    name = re.sub(r"\s+(city|town|shi|cun|zhen|xiang|village|county|district|subdistrict)$", "", _folded(name))
    return re.sub(r"[^a-z0-9]", "", name)


def _km(a: Place, b: Place) -> float:
    return distance_km(a.lat, a.lon, b.lat, b.lon)


def is_clear(places: list[Place], name: str) -> bool:
    """Whether the geocoder's first candidate is plainly what the name means: a capital or a seat, or a town
    ten times the size of every namesake far from it. Ten villages of one name without a population are not."""
    if not places:
        return False
    first = places[0]
    rivals = [p for p in places[1:] if _bare(p.name) == _bare(name) and _km(first, p) >= FAR_KM]
    biggest = max((p.population or 0 for p in rivals), default=0)
    return first.seat or (first.population or 0) >= max(TOWN_POPULATION, 10 * biggest)


def choose(name: str, places: list[Place], spots: list[Place]) -> tuple[Place | None, list[Place], bool]:
    """Which of the geocoder's `places` and OpenStreetMap's `spots` a name stands for: the geocoder's first when
    it is clear; else the most notable spot (a district, a park, a mountain with a Wikipedia article); else
    whatever was found first. Returns the choice, the other candidates worth naming (far from it, not an area
    that holds it), and whether the choice is a guess between places far apart."""
    clear = is_clear(places, name)
    ranked = sorted(spots, key=lambda s: s.kind in NOT_TO_STAY_AT)  # stable: Nominatim's order otherwise
    notable = [s for s in ranked if (s.importance or 0) >= NOTABLE]
    if clear:
        chosen = places[0]
    elif notable:
        chosen = notable[0]
    else:
        chosen = places[0] if places else ranked[0] if ranked else None
    if chosen is None:
        return None, [], False
    # A clear town's namesakes are the geocoder's list, which a trip shows apart; a guess names them all.
    named = [] if clear else [p for p in places if _bare(p.name) == _bare(name)]
    named += [s for s in ranked if (s.importance or 0) >= NOTABLE or _bare(s.name) == _bare(name)]
    others: list[Place] = []
    for other in named:
        if other is chosen or other.kind in NOT_TO_STAY_AT or other.contains(chosen.lat, chosen.lon):
            continue
        if _km(chosen, other) >= SAME_PLACE_KM and all(_km(o, other) >= SAME_PLACE_KM for o in others):
            others.append(other)
    return chosen, others, not clear and any(_km(chosen, o) >= FAR_KM for o in others)


def candidate_json(place: Place, chosen: Place) -> dict:
    return {
        "name": place.name,
        "kind": place.kind,
        "within": place.where(),
        "lat": place.lat,
        "lon": place.lon,
        "km": round(_km(chosen, place)),
        "from": place.found_in,
    }


def ambiguity(name: str, chosen: Place, others: list[Place], shown: int = 3) -> str:
    def said(place):
        return f"{place.name} ({place.kind}, {place.where()}, {round(_km(chosen, place))} km away)"

    more = f" and {len(others) - shown} more" if len(others) > shown else ""
    return (
        f"{name} is ambiguous: distances are measured from {chosen.name} ({chosen.kind}, {chosen.where()}); "
        f"other places of this name: {', '.join(said(p) for p in others[:shown])}{more}. Pass the city or the "
        f'country with the name, as "{name}, {chosen.region or chosen.country}"'
    )


@dataclass(frozen=True)
class Found:
    place: Place  # what was chosen
    center: dict  # its point to measure from, `from` which source, its `kind`, and the other candidates


async def _osm(net: Net, query: str, country_code: str | None) -> list:
    params = {"q": query, "format": "jsonv2", "limit": 10, "extratags": 1, "addressdetails": 1}
    if country_code:
        params["countrycodes"] = country_code.lower()
    response = await net.request(
        "nominatim",
        "GET",
        NOMINATIM,
        params=params,
        headers={"user-agent": AGENT},
        cache_ttl=30 * 86400,
        reuse_if=lambda r: r.status == 200,
        timeout=15,
    )
    return response.json() if response.status == 200 else []


async def find(net: Net, asked: str, country: str | None = None) -> Found | None:
    """The point a name stands for, as a person writes it: a town, a district with its city ("Trastevere,
    Rome"), a park or a mountain ("Plitvice Lakes National Park"), a landmark ("Eiffel Tower, Paris"). The geocoder
    knows towns by GeoNames, which may hold villages of a district's name and not the district, and no park by
    the name people use; OpenStreetMap, asked once, knows them and ranks them by Wikipedia's links
    (docs/geo.md). A town is then given its centre as `centre` finds it. Three requests at most, each kept for a
    month; a failure of either search costs only its candidates."""
    head, _, rest = asked.partition(",")
    head, qualifier = head.strip(), (country or rest.strip() or None)
    try:
        places = await locate(net, head, qualifier) if qualifier else await locate(net, head)
    except Exception:
        places = []
    clear = is_clear(places, head)
    codes = {p.country_code for p in places}
    code = places[0].country_code if clear else (next(iter(codes)) if len(codes) == 1 else None)
    # A country is the countrycodes filter; a city or a region stays in the words, where Nominatim reads it.
    plain = code and (qualifier is None or in_country(places[0], qualifier))
    try:
        answer = await _osm(net, head if plain else asked, code)
    except Exception:
        answer = []
    chosen, others, guessed = choose(head, places, parse_hits(answer))
    if chosen is None:
        return None
    if chosen.found_in == "geonames":
        point = await centre(net, chosen, answer if isinstance(answer, list) else [])
    else:
        point = {"name": chosen.label(), "lat": chosen.lat, "lon": chosen.lon, "from": "openstreetmap"}
        point["credit"] = POINT_CREDIT
    point.update(kind=chosen.kind, within=chosen.where(), asked=asked)
    if others:
        point["other_candidates"] = [candidate_json(p, chosen) for p in others[:5]]
    if guessed:
        point["ambiguous"] = ambiguity(head, chosen, others)
    return Found(chosen, point)


async def with_roads(
    net: Net, lat: float, lon: float, airports: list[dict], at_most: int = 4
) -> tuple[list[dict], str]:
    """Add the drive from each of the nearest airports to the place: `km_road` and `minutes_road`, by car, without
    traffic, waiting at a border or a ferry. A routing service that does not answer costs these fields, nothing
    else: the airports keep their straight-line distance. Returns the airports and a note on what was done."""
    near = [a for a in airports[:at_most] if a["iata"] in _AIRPORTS]
    if not near:
        return airports, ""
    points = ";".join(
        f"{lon:.5f},{lat:.5f}"
        for lon, lat in [(lon, lat)] + [(_AIRPORTS[a["iata"]]["lon"], _AIRPORTS[a["iata"]]["lat"]) for a in near]
    )
    try:
        response = await net.request(
            "routing",
            "GET",
            ROUTING + points,
            params={
                "sources": ";".join(str(i) for i in range(1, len(near) + 1)),
                "destinations": "0",
                "annotations": "duration,distance",
            },
            headers={"user-agent": AGENT},
            cache_ttl=30 * 86400,
            timeout=20,
        )
        table = response.json()
        if table.get("code") != "Ok":
            raise ValueError(table.get("code"))
        for airport, km, seconds in zip(near, table["distances"], table["durations"]):
            if km[0] is not None and seconds[0] is not None:
                airport["km_road"] = round(km[0] / 1000)
                airport["minutes_road"] = round(seconds[0] / 60)
    except Exception as exc:  # the drive is a courtesy: never fail a trip over it
        return airports, f"road distances unavailable ({type(exc).__name__}); km_straight is a straight line"
    return airports, ROAD_CREDIT
