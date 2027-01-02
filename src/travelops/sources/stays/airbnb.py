"""Airbnb SSR adapter from docs/sources/airbnb.md.

Recipe attribution (MIT, licenses in NOTICE):
Copyright (c) 2026 Suzzzzik, https://github.com/Suzzzzik/fare-scraper/blob/main/stays.py
Copyright (c) 2024 John, https://github.com/johnbalvin/pyairbnb/blob/main/src/pyairbnb/standardize.py
"""

import math
from urllib.parse import quote
from ..base import Coverage, NotConfigured, applied_bars, budget_spent


def challenge(response):
    body = response.body.lower()
    if len(body) < 5000 and (b"captcha" in body or b"<title>challenge" in body or b"access denied" in body):
        return "Airbnb returned an anti-bot refusal"
    return None


# A results page holds 18 listings; its `paginationInfo.pageCursors` lead to the next ones (`cursor=`, verified
# 2026-10-08). PAGES is how far one search goes: eight, for the cheap pages below.
PAGES = 8
LOWERINGS = 2
# Airbnb reads a place's name through a map search that can land on a street of that name in another town
# ("Istanbul, Turkey" became a street in Zonguldak, "Shanghai, China" Vancouver; 2026-10-08). With the place's
# centre known, the search names the map's box instead: BOX_KM each way from it (verified 2026-10-08).
BOX_KM = 15
# Airbnb ranks its own way and has no order by price: of "1,000+" Ljubljana listings six pages read 108, and a
# Trnovo flat at 316 EUR for nine nights was not among them. The pages after the first are read under a ceiling
# for the whole stay (`price_max` with `price_filter_input_type` 2): the asked one, or else the cheapest quarter
# of the first page's totals, lowered once when Airbnb counts more under it than the pages left can read: under
# 411 EUR it counted 213 for those nine nights, under 320 EUR 75, the flat among them (2026-10-10).
CHEAP_SHARE = 0.25
# With a ceiling asked, everything under it is read: the price axis is cut into bands Airbnb pages through
# whole (it gives one search 15 pages, 270 listings, and counts up to "1,000+"), and the listings read are set
# against its count. Bands meet at their edges, so a listing on an edge is counted twice: the count can only
# overstate, and a search is never called complete that was not (2026-10-10: 139 places between 300 and 400 EUR,
# the totals read all inside).
BAND_PAGES = 15
SWEEP_PAGES = 30
LATE = (
    "partial results: the time for one answer ran out, and the dearer listings were not all read; a lower max_total "
    "reads all of a smaller part"
)


def band(totals: list[float]) -> int | None:
    """The ceiling for the cheap pages: a quarter of the first page's totals are under it."""
    if len(totals) < 4:
        return None
    ordered = sorted(totals)
    return int(ordered[int(len(ordered) * CHEAP_SHARE)]) + 1


def places(body: bytes) -> int | None:
    """How many listings Airbnb counts for the search, from its button ("Show 213 places", "Show 1,000+ places")."""
    import re

    found = re.search(rb'"searchButtonText":"Show ([\d,]+)\+? places?"', body)
    return int(found[1].replace(b",", b"")) if found else None


def price_params(query, ceiling: int | None, floor: int | None = None) -> dict:
    if ceiling is None:
        return {}
    return {
        "price_filter_input_type": 2,
        "price_filter_num_nights": query.nights,
        **({"price_min": floor} if floor else {}),
        "price_max": ceiling,
    }


def box(lat: float, lon: float, km: float = BOX_KM) -> dict:
    import math

    dlat, dlon = km / 111.0, km / (111.0 * max(math.cos(math.radians(lat)), 0.01))
    return {
        "ne_lat": round(lat + dlat, 5),
        "ne_lng": round(lon + dlon, 5),
        "sw_lat": round(lat - dlat, 5),
        "sw_lng": round(lon - dlon, 5),
        "search_by_map": "true",
        "search_type": "user_map_move",
        "zoom": 11,
    }


def cursors_of(body: bytes) -> list[str]:
    import json
    import re

    match = re.search(rb'"pageCursors":(\[[^\]]*\])', body)
    try:
        return [c for c in json.loads(match[1]) if isinstance(c, str)] if match else []
    except ValueError:
        return []


def _taxes_note(offers) -> str:
    """Airbnb's total includes its fees; it says of most cards that the taxes come on top, and of some nothing."""
    untaxed = sum(1 for offer in offers if offer.rate.before_taxes)
    fees = "the total includes Airbnb's fees" if any(o.rate.fees_included for o in offers) else "fees not stated"
    if untaxed == len(offers):
        return f"{fees}; every total is before taxes, whose amount is not stated"
    return f"{fees}; {untaxed} of {len(offers)} totals are before taxes (amount not stated), the others do not say"


class Source:
    name = "airbnb"

    def max_requests(self, query):
        return SWEEP_PAGES if query.max_night_eur else PAGES

    ceiling: int | None = None  # what the pages after the first were read under, for the notes
    asked: bool = False
    counted: int | None = None  # Airbnb's count under the asked ceiling
    cut: bool = False  # the sweep ran out of pages before its bands did
    late: bool = False  # it ran out of time
    why: str | None = None  # why the sweep was cut: "pages", "budget", "time", "refused"
    reached: int | None = None  # the total (EUR) everything cheaper than which was read, when it was cut

    async def fetch(self, query, ctx):
        if query.rooms != 1:
            raise NotConfigured("Airbnb SSR searches do not represent multiple rooms")
        if query.max_night_eur:
            return await self._sweep(query, ctx, int(query.max_night_eur * query.nights))
        first = await self._page(query, ctx, None)
        raws, pages = [first], cursors_of(first)[1:PAGES]
        self.ceiling, self.asked = None, False
        try:
            totals = [
                float(o.rate.total.amount)
                for o in self.parse([first], query, ctx.now()).offers
                if o.rate.total.currency == "EUR"
            ]
        except Exception:  # a first page not understood is reported by parse, not here
            totals = []
        if (cheap := band(totals)) is not None:
            asked_pages = 1
            try:
                under = await self._page(query, ctx, None, cheap)
                # More listings under it than the pages left can read: lowered toward the cheapest total
                # seen, by the square root of the share that fits (counts grew with the square of the
                # ceiling's height above the cheapest: 75, 147, 213 under 320, 372, 411 EUR), at most twice.
                while asked_pages <= LOWERINGS:
                    count, room = places(under), 18 * (PAGES - 1 - asked_pages)
                    if not count or count <= room:
                        break
                    lower = int(min(totals) + (cheap - min(totals)) * math.sqrt(room / count))
                    if not min(totals) < lower < cheap:
                        break
                    cheap, asked_pages = lower, asked_pages + 1
                    under = await self._page(query, ctx, None, cheap)
            except Exception as exc:
                from ...net.client import Blocked

                if isinstance(exc, Blocked):
                    raise
                return raws
            self.ceiling = cheap
            raws.append(under)
            pages = cursors_of(under)[1 : PAGES - asked_pages]
        for cursor in pages:
            try:
                raws.append(await self._page(query, ctx, cursor, self.ceiling))
            except Exception as exc:  # a later page lost costs its listings, not the search
                from ...net.client import Blocked

                if isinstance(exc, Blocked):
                    raise
                break
        return raws

    async def _sweep(self, query, ctx, ceiling: int) -> list[bytes]:
        """Everything under the ceiling, band by band from the cheapest; a band Airbnb counts more for than it
        pages through is halved."""
        from ...net.client import Blocked

        self.ceiling, self.asked, self.cut, self.late = ceiling, True, False, False
        self.why = self.reached = None
        floor = min(int(query.start(self.name)), ceiling - 1)
        raws, bands, leaves, left = [], [(floor, ceiling)], [], SWEEP_PAGES
        whole: int | None = None

        def cut(why: str, low: int) -> None:
            self.cut, self.why, self.late = True, why, self.late or why == "time"
            self.reached = low if self.reached is None else min(self.reached, low)

        while bands:
            low, high = bands.pop(0)
            if left <= 0 or (raws and budget_spent(ctx, self.name)):
                cut("pages" if left <= 0 else "budget", low)
                break
            try:
                body = await self._page(query, ctx, None, high, low)
            except (TimeoutError, Blocked) as exc:
                if not raws:
                    raise
                cut("time" if isinstance(exc, TimeoutError) else "refused", low)
                break
            left -= 1
            raws.append(body)
            count = places(body)
            if whole is None and low == floor and high == ceiling:
                whole = count
            if count is None:
                self.cut = True  # no count: what this band holds is not known
                continue
            if count >= 1000 or count > 18 * BAND_PAGES:
                middle = (low + high) // 2
                if low < middle < high:
                    bands[:0] = [(low, middle), (middle, high)]
                    continue
                self.cut = True
            leaves.append(count)
            cursors = cursors_of(body)
            if 18 * len(cursors) < count:
                self.cut = True
            for cursor in cursors[1:]:
                if left <= 0:
                    cut("pages", low)
                    break
                try:
                    raws.append(await self._page(query, ctx, cursor, high, low))
                except Exception as exc:
                    cut("time" if isinstance(exc, TimeoutError) else "refused" if isinstance(exc, Blocked) else "fault", low)
                    break
                left -= 1
            if self.reached is not None:
                break
        self.counted = whole if whole is not None and whole < 1000 else (sum(leaves) if not self.cut else None)
        return raws

    async def _page(self, query, ctx, cursor, ceiling=None, floor=None):
        response = await ctx.in_time(ctx.net.request(
            self.name,
            "GET",
            "https://www.airbnb.com/s/" + quote(query.place, safe="") + "/homes",
            params={**({"cursor": cursor} if cursor else {}),
                **(box(*query.center) if query.center else {}),
                **price_params(query, ceiling, floor),
                "checkin": query.checkin.isoformat(),
                "checkout": query.checkout.isoformat(),
                "adults": query.adults,
                # Airbnb counts under-twos apart; without ages every child is a child.
                "children": sum(1 for age in query.children_ages if age >= 2)
                if query.children_ages
                else query.children,
                "infants": sum(1 for age in query.children_ages if age < 2),
                "currency": "EUR",
            },
            headers={"accept-language": "en-US,en;q=0.9"},
            impersonate="chrome",
            blocked_if=challenge,
        ))
        if response.status != 200:
            from ..base import ParseError

            raise ParseError(f"Airbnb search returned HTTP {response.status}")
        return response.body

    def parse(self, raws, query, seen_at):
        import base64
        import json
        import re
        from urllib.parse import urlencode
        from ...core.common import Link
        from ...core.stays import Claim, Stay, Rate, StayOffer, kind_of_listing, rating_out_of_10
        from ..base import Parsed, ParseError
        from ._html import Tree, money

        def contexts(node):
            if isinstance(node, dict):
                if isinstance(node.get("staysSearch"), dict):
                    yield node["staysSearch"]["results"]
                for value in node.values():
                    yield from contexts(value)
            elif isinstance(node, list):
                for value in node:
                    yield from contexts(value)

        def total_price(price):
            primary, secondary = price.get("primaryLine") or {}, price.get("secondaryLine") or {}
            for line in (secondary, primary):
                qualifier = " ".join(str(line.get(k) or "") for k in ("qualifier", "accessibilityLabel", "price"))
                explicit = "total" in qualifier.lower() or re.search(rf"\b{query.nights}\s+nights?\b", qualifier, re.I)
                if line is primary and price.get("displayPriceStyle") == "TOTAL_ONLY":
                    explicit = True
                if explicit:
                    value = line.get("discountedPrice") or line.get("price")
                    if value:
                        return money(str(value)), struck(line.get("originalPrice"))

            def totals(node):
                if isinstance(node, dict):
                    if "total" in str(node.get("description", "")).lower() and node.get("priceString"):
                        yield money(node["priceString"])
                    for value in node.values():
                        yield from totals(value)
                elif isinstance(node, list):
                    for value in node:
                        yield from totals(value)

            candidates = list(totals(price.get("explanationData", {})))
            if candidates:
                return candidates[-1], None
            raise ParseError("full-stay total missing; nightly rates cannot establish fees")

        def struck(value):
            """The struck-through price on the line the total is read from: "€80 for 2 nights, originally €89", the
            same nights and the same currency as the total. Airbnb strikes a price at least 10% under the host's
            median of the past 60 nights, or before an early booking discount; its word, not verified."""
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                return money(value)
            except ParseError:
                return None  # a struck price not understood costs the claim, not the card

        offers, seen = {}, set()
        total_count, unpriced, monthly = None, 0, 0
        try:
            for raw in raws:
                # "Prices include all fees", "Trip price, includes all fees": the page says it once for its cards.
                all_fees = True if re.search(rb"includes? all fees", raw) else None
                tree = Tree(raw).root
                script = tree.find(id="data-deferred-state-0")
                if not script:
                    if any(n.tag == "form" and n.attrs.get("method", "").lower() == "post" for n in tree.walk()):
                        raise ParseError("Airbnb country-domain POST handoff; not submitted")
                    raise ParseError("Airbnb deferred search state missing")
                data = json.loads(script.text())
                found = list(contexts(data["niobeClientData"]))
                if not found:
                    raise ParseError("staysSearch.results context missing")
                for results in found:
                    listings = results["searchResults"]
                    if not isinstance(listings, list):
                        raise ParseError("searchResults is not a list")
                    pagination = results.get("paginationInfo") or {}
                    total_count = pagination.get("totalCount", total_count)
                    for item in listings:
                        if item.get("__typename") != "StaySearchResult":
                            raise ParseError("unknown search result typename")
                        listing = item["demandStayListing"]
                        source_id = base64.b64decode(listing["id"] + "===").decode().rsplit(":", 1)[-1]
                        if not source_id.isdigit():
                            raise ParseError("room identifier is not numeric")
                        seen.add(source_id)
                        name = listing["description"]["name"]["localizedStringWithTranslationPreference"]
                        coordinates = listing.get("location", {}).get("coordinate") or {}
                        rating_label = item.get("avgRatingLocalized") or ""
                        match = re.match(r"\s*(\d+(?:\.\d+)?)\s*(?:\(([\d,]+)\))?", rating_label)
                        rating = float(match[1]) if match else None
                        if rating is not None and not 0 <= rating <= 5:
                            raise ParseError("rating outside 0-5")
                        reviews = int(match[2].replace(",", "")) if match and match[2] else None
                        photos = tuple(
                            dict.fromkeys(
                                p["picture"]
                                for p in item.get("contextualPictures", [])
                                if isinstance(p.get("picture"), str)
                                and p["picture"].startswith(("http://", "https://"))
                            )
                        )
                        shown = item.get("structuredDisplayPrice") or {}
                        if shown.get("displayPriceStyle") == "MONTHLY":
                            # From 28 nights Airbnb shows a price a month, not the stay's total; it is not one.
                            monthly += 1
                            continue
                        # "€77 total before taxes" in the price's details: the taxes are on top, their amount
                        # unknown until the payment step. A card that does not say so leaves them not stated.
                        untaxed = "before taxes" in json.dumps(shown).lower()
                        try:
                            total, was = total_price(item["structuredDisplayPrice"])
                        except ParseError:
                            # A card that shows a nightly rate only: its fees are unknown, so it is left out, not
                            # the whole answer.
                            unpriced += 1
                            continue
                        url = f"https://www.airbnb.com/rooms/{source_id}?" + urlencode(
                            {
                                "check_in": query.checkin.isoformat(),
                                "check_out": query.checkout.isoformat(),
                                "adults": query.adults,
                                "children": query.children,
                            }
                        )
                        content = item.get("structuredContent") or {}
                        beds = [
                            line["body"]
                            for line in content.get("mapPrimaryLine") or content.get("primaryLine") or []
                            if isinstance(line, dict) and isinstance(line.get("body"), str)
                        ]
                        title = item.get("title") if isinstance(item.get("title"), str) else None
                        room = ", ".join(filter(None, [title, *beds])) or None
                        free = any(
                            message.get("type") == "FREE_CANCELLATION_HIGHLIGHT"
                            for message in item.get("paymentMessages") or []
                            if isinstance(message, dict)
                        )
                        offers[source_id] = StayOffer(
                            Stay(
                                self.name,
                                source_id,
                                name,
                                kind_of_listing(title),
                                coordinates.get("latitude"),
                                coordinates.get("longitude"),
                                rating_out_of_10(rating, 5),
                                reviews,
                                photos,
                            ),
                            Rate(
                                total,
                                self.name,
                                self.name,
                                Link(url, "property"),
                                seen_at,
                                room=room,
                                # Only what the card says: silence is not "no free cancellation".
                                free_cancellation=True if free else None,
                                before_taxes=untaxed,
                                fees_included=all_fees,
                                claim=Claim.struck(was, total) if was is not None else None,
                            ),
                        )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ParseError(f"Airbnb search fields: {exc}") from exc
        month_note = (
            [
                f"{monthly} listings showed a monthly price, which Airbnb shows from 28 nights instead of the "
                "stay's total, and were left out: open the search on Airbnb for their totals"
            ]
            if monthly
            else []
        )
        read = Coverage(
            len(seen),
            self.counted if self.asked else None,
            float(self.ceiling) if self.asked else None,
            self.asked and not self.cut and self.counted is not None and len(seen) >= self.counted,
            "time" if self.late else self.why,
            float(self.reached) if self.asked and self.reached is not None else None,
            applied_bars(query, rating=False),
        )
        if not offers:
            if unpriced and not monthly:
                raise ParseError("full-stay total missing on every card; nightly rates cannot establish fees")
            where = f"within {BOX_KM} km of the place's centre" if query.center else "for this place"
            return Parsed([], month_note or [f"Airbnb listed nothing {where} at these dates"], read)
        coverage = f"{len(offers)} listings from {len(raws)} pages of 18; " + (
            f"total {total_count}" if total_count is not None else "Airbnb gives no exact total"
        )
        if self.asked:
            coverage += (
                f"; everything Airbnb has under {self.ceiling} EUR for the stay: {len(seen)} read of {self.counted} "
                "it counts"
                if read.complete
                else f"; under {self.ceiling} EUR for the stay {len(seen)} read of "
                + (f"{self.counted} Airbnb counts" if self.counted is not None else "a count Airbnb did not give")
                + ": not all of it"
            )
        elif self.ceiling is not None and len(raws) > 1:
            coverage += (
                f"; the first page as Airbnb ranks it, the others under {self.ceiling} EUR for the stay (the "
                "cheapest quarter of the first page): Airbnb has no order by price; with no ceiling asked not "
                "everything is read"
            )
        return Parsed(
            list(offers.values()),
            [
                coverage,
                *([LATE] if self.late else []),
                "amenities are not in search cards; stay_details reads them from the listing page",
                _taxes_note(list(offers.values())),
                *([f"{unpriced} listings showed a nightly rate only and were left out"] if unpriced else []),
                *month_note,
            ],
            read,
        )

    async def fetch_details(self, url, place, ctx):
        response = await ctx.net.request(
            self.name,
            "GET",
            url,
            headers={"accept-language": "en-US,en;q=0.9"},
            impersonate="chrome",
            blocked_if=challenge,
        )
        if response.status != 200:
            from ..base import SourceFault

            raise SourceFault(f"Airbnb listing page returned HTTP {response.status}")
        return response.body

    def parse_details(self, raw):
        """Facts from a listing page. The host's own prose is left out: free text from a site is not for an agent."""
        import json
        from ...core.stays import kind_of_listing
        from ..base import ParseError
        from ._html import Tree

        script = Tree(raw).root.find(id="data-deferred-state-0")
        if not script:
            raise ParseError("Airbnb listing state missing")
        try:
            data = json.loads(script.text())["niobeClientData"][0][1]["data"]
            node = data["node"]
            page = node["pdpPresentation"]
            groups = page["amenities"]["seeAllAmenitiesGroups"]
            listed = [(a["title"], a.get("available") is not False) for g in groups for a in g["amenities"]]
            location = page.get("location") or {}

            def images(value):
                # Photos of the place are the `mediaItems` of the page sections; icons elsewhere are not photos.
                if isinstance(value, dict):
                    for item in value.get("mediaItems") or []:
                        if isinstance(item, dict) and isinstance(item.get("baseUrl"), str):
                            yield item["baseUrl"]
                    for item in value.values():
                        yield from images(item)
                elif isinstance(value, list):
                    for item in value:
                        yield from images(item)

            sharing = page.get("sharingConfig") or {}
            return {
                "kind": kind_of_listing(sharing.get("propertyType")),
                "kind_as_listed": sharing.get("propertyType"),
                "lat": float(location["latitude"]) if location.get("latitude") is not None else None,
                "lon": float(location["longitude"]) if location.get("longitude") is not None else None,
                "address": None,
                "amenities": list(dict.fromkeys(title for title, there in listed if there)),
                "not_available": list(dict.fromkeys(title for title, there in listed if not there)),
                "photos": list(dict.fromkeys(images(data.get("presentation") or {})))[:30],
                "check_in": None,
                "check_out": None,
                "rules": [],
                "scores": {},
            }
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ParseError(f"Airbnb listing fields: {exc}") from exc
