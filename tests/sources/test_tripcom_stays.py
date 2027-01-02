import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from travelops.core.money import Money
from travelops.core.stays import Claim, StayQuery
from travelops.net.cache import RawCache
from travelops.search import deadline
from travelops.sources.base import NotConfigured, ParseError
from travelops.sources.stays import tripcom
from travelops.sources.stays.tripcom import Source

FIXTURES = Path(__file__).parents[1] / "fixtures" / "tripcom"
PAGE = (FIXTURES / "shanghai-hotels-2026-12-01.html").read_bytes()
KEYWORDS = (FIXTURES / "keywords-okura.json").read_bytes()
NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)
QUERY = StayQuery("Shanghai, China", date(2026, 12, 1), date(2026, 12, 30), adults=1)


def test_the_list_inside_the_page_is_read_with_its_total_and_taxes():
    parsed = Source().parse([PAGE], QUERY, NOW)
    assert [o.stay.name for o in parsed.offers] == [
        "Orange Hotel (Shanghai Bund South Zhongshan Road)",
        "Dayin International Youth Hostel(East Nanjing Road & The Bund)",
    ]
    hotel, hostel = parsed.offers
    assert (hotel.rate.total.amount, hotel.rate.charges.amount) == (Decimal("1883.75"), Decimal("0"))
    assert hotel.rate.all_in().amount == Decimal("1883.75"), "what Trip.com says the stay costs in all"
    assert round(hostel.rate.total.amount) == 534, "after the discounts, not the 1158.47 before them"
    assert hotel.rate.pay_at_property is False, "prepaid online"
    assert hotel.stay.kind == "hotel" and hotel.stay.rating == 9.6 and hotel.stay.reviews == 4925
    assert (hotel.stay.lat, hotel.stay.lon) == (31.21470220009834, 121.4956524570794), "WGS84, not China's GCJ-02"
    assert hotel.rate.free_cancellation is True and hotel.rate.room.startswith("Deluxe Double Bed Room")
    assert hotel.rate.link.url.startswith(tripcom.DETAIL) and "hotelId=83740608" in hotel.rate.link.url
    assert hostel.stay.kind == "shared_room", "priced per bed"
    assert any("1 stays without a price" in note for note in parsed.notes)


def test_a_page_without_its_list_is_not_an_empty_city():
    with pytest.raises(ParseError):
        Source().parse([b"<html>Verify you are human</html>"], QUERY, NOW)


def test_the_search_box_names_the_hotel_and_its_city():
    found = tripcom.keywords_of([b"{}", KEYWORDS])
    assert tripcom.hotel_of(found) == ("369832", 2, "Okura Garden Hotel Shanghai")
    assert tripcom.city_of(found, "Shanghai, China") is None, "a hotel is not a city"
    city = {"keyword": {}, "controlInfo": {"regionInfo": {"displayCityModel": {"countryName": "China"},
                                                          "basicCityModel": {"cityId": 2}}}}
    assert tripcom.city_of([city], "Shanghai, China") == 2
    assert tripcom.city_of([city], "Shanghai, Peru") is None


def test_the_city_is_the_one_near_the_place_or_in_its_country_by_any_of_its_names():
    def city(cid, country, lat, lon):
        return {"keyword": {"keywordContentInfo": {"coordinateItemList": [
            {"coordinateType": "NORMAL", "latitude": str(lat), "longitude": str(lon)}]}},
            "controlInfo": {"regionInfo": {"displayCityModel": {"countryName": country},
                                           "basicCityModel": {"cityId": cid}}}}

    istanbul = city(532, "Türkiye", 41.00527, 28.97696)
    assert tripcom.city_of([istanbul], "Istanbul, Turkey") == 532, "Trip.com writes Türkiye"
    namesake = city(9, "Türkiye", 41.18, 32.35)
    assert tripcom.city_of([namesake, istanbul], "Istanbul, Turkey", (41.01, 28.95)) == 532, "the one near"
    assert tripcom.city_of([namesake], "Istanbul", (41.01, 28.95)) is None


def test_the_list_url_carries_the_party_and_the_hotel():
    url = tripcom.list_url(StayQuery("Shanghai", date(2026, 12, 1), date(2026, 12, 30), adults=2, rooms=1), 2,
                           ("369832", "Okura Garden Hotel Shanghai"))
    assert "city=2" in url and "adult=2" in url and "crn=1" in url and "optionId=369832" in url


async def test_a_city_is_typed_once_and_kept(tmp_path):
    typed = []

    class Browser:
        async def search(self, source, url, pattern, typed_=None, **kwargs):
            if kwargs.get("typed"):
                typed.append(kwargs["typed"][1])
                return [json.dumps({"data": {"mainKeywordList": {"keywords": [
                    {"keyword": {}, "controlInfo": {"regionInfo": {"displayCityModel": {"countryName": "China"},
                                                                    "basicCityModel": {"cityId": 2}}}}
                ]}}}).encode()]
            assert "city=2" in url
            return [PAGE]

    ctx = SimpleNamespace(browser=Browser(), net=SimpleNamespace(cache=RawCache(None)))
    assert len(await Source().fetch(QUERY, ctx)) == 1
    await Source().fetch(QUERY, ctx)
    assert typed == ["Shanghai"], "the city's id is kept"


async def test_children_are_not_configured():
    with pytest.raises(NotConfigured):
        await Source().fetch(StayQuery("Shanghai", date(2026, 12, 1), date(2026, 12, 30), children=1), None)


def test_later_pages_come_as_json_and_a_hotel_seen_twice_is_one():
    first = tripcom.list_data(PAGE)["hotelList"]
    later = json.dumps({"data": {"hotelList": first[:1] + [dict(first[0], hotelInfo=dict(
        first[0]["hotelInfo"], summary={"hotelId": "777"}))]}}).encode()
    parsed = Source().parse([PAGE, later], QUERY, NOW)
    assert [o.stay.source_id for o in parsed.offers] == ["83740608", tripcom.list_data(PAGE)["hotelList"][1][
        "hotelInfo"]["summary"]["hotelId"], "777"]
    assert parsed.notes[0].startswith("only the start of the list as Trip.com ranks it: 3 stays from 2 pages")


def test_a_stay_paid_at_the_hotel_costs_what_the_card_says_with_taxes():
    layer = {"roomQuantityDays": {"content": "€816.00"}, "payTax": {"content": ""},
             "total": {"title": "Pay at Hotel", "content": "€816.00"}}
    explained = "Total price: €906\n1 room × 4 nights incl. taxes & fees"
    assert tripcom.stay_total(explained, layer).amount == Decimal("906")
    assert tripcom.stay_total("Total price: €284\n1 room × 4 nights incl. taxes & fees",
                              {"total": {"content": "€284.28"}}).amount == Decimal("284.28")


def test_a_total_stated_with_taxes_is_all_in_and_one_that_does_not_say_is_not():
    hotel, _ = Source().parse([PAGE], QUERY, NOW).offers
    assert (hotel.rate.price_basis(), hotel.rate.fees_included) == ("total_with_taxes", True), "incl. taxes & fees"
    silent = PAGE.replace(b" incl. taxes & fees", b"")
    assert silent != PAGE
    for offer in Source().parse([silent], QUERY, NOW).offers:
        assert offer.rate.charges is None and offer.rate.price_basis() == "not_stated"


def _page_with(change) -> bytes:
    """The fixture's list as a later page (JSON), after `change(hotels)`."""
    hotels = json.loads(json.dumps(tripcom.list_data(PAGE)["hotelList"]))
    change(hotels)
    return json.dumps({"data": {"hotelList": hotels}}).encode()


def test_a_struck_price_is_the_sites_claim_on_the_whole_stay_with_its_taxes():
    hotel, hostel = Source().parse([PAGE], QUERY, NOW).offers
    assert hotel.rate.claim is None, "no struck price (deletePrice 0)"
    # The card strikes €40 a night (before taxes, to the euro: €1,158.47 / 29 nights); the layer takes €653.88 of
    # discounts off €1,158.47 + €29.81 taxes, leaving the €534.40 kept. 534.40 + 653.88 = 1188.28: the site's
    # "55% off".
    assert hostel.rate.claim == Claim(55, "struck_price", Money("1188.28", "EUR"))
    tag = tripcom.list_data(PAGE)["hotelList"][1]["roomInfo"][0]["roomTags"]["discountTags"][0]["tagTitle"]
    assert tag == f"{hostel.rate.claim.percent}% off", "the struck price makes the site's own label"


def test_a_struck_price_that_is_not_the_same_stay_makes_no_claim():
    def struck(value):
        return lambda hotels: hotels[1]["roomInfo"][0]["priceInfo"].update(deletePrice=value)

    def layer(hotels):
        return hotels[1]["roomInfo"][0]["priceInfoLayer"]["payInfo"]

    def no_discounts(hotels):
        del layer(hotels)["promotion"]

    def dollars(hotels):
        hotels[1]["roomInfo"][0]["priceInfo"]["currency"] = "USD"

    def paid_at_hotel(hotels):
        layer(hotels)["total"] = {"title": "Pay at Hotel", "content": "€500.00"}

    for change in (struck(60), struck(0), struck(None), no_discounts, dollars, paid_at_hotel):
        hostel = Source().parse([_page_with(change)], QUERY, NOW).offers[1]
        assert hostel.rate.claim is None, change


def test_the_hotel_class_is_kept_only_when_trip_com_says_it_is_an_official_star():
    hotel, hostel = Source().parse([PAGE], QUERY, NOW).offers
    assert (hotel.stay.stars, hostel.stay.stars) == (3, None)
    for star in (0, 6, "3", None):
        page = _page_with(lambda hotels: hotels[0]["hotelInfo"]["hotelStar"].update(star=star))
        assert Source().parse([page], QUERY, NOW).offers[0].stay.stars is None, star


CAPPED = replace(
    QUERY, min_rating=8.5, max_night_eur=39.2, center=(31.2304, 121.4737), within_km=5.0, must_have=("washer", "view")
)


def _list_page(ids_and_totals, last=False, count=102):
    """A later page of the list with these hotels, each a copy of the recorded one at its own total."""
    hotels = []
    for ident, total in ids_and_totals:
        hotel = json.loads(json.dumps(tripcom.list_data(PAGE)["hotelList"][0]))
        hotel["hotelInfo"]["summary"]["hotelId"] = ident
        hotel["roomInfo"][0]["priceInfo"]["priceExplanation"] = f"Total price: €{total}\n1 room incl. taxes & fees"
        hotel["roomInfo"][0]["priceInfoLayer"] = {}
        hotels.append(hotel)
    extra = {"hotelTotalCount": count, "isLastPage": last}
    return json.dumps({"data": {"hotelList": hotels, "hotelListAddtionInfo": extra}}).encode()


def test_under_a_ceiling_the_page_is_asked_for_with_its_own_filters_cheapest_first():
    assert tripcom.filters(CAPPED).split(",") == [
        "29~1*29*1~1*2", "17~3*17*3", "80~0~1*80*0", "15~Range*15*0~40", "6~9*6*9",
        "14~6*14*6.0", "13~0*13*31.230400~121.473700~point~0~2*1", "77~207*77*207",
    ]  # fmt: skip
    near = tripcom.filters(replace(CAPPED, near=(31.2, 121.4)))
    assert "31.200000~121.400000" in near, "the distance is from the point asked for, not the town's centre"
    assert "*6*" not in tripcom.filters(replace(CAPPED, min_rating=6.5)), "no filter of the page is that low"


def test_a_list_read_to_its_last_page_is_everything_whatever_it_counted_at_first():
    raws = [_list_page([("1", 100), ("2", 120)]), _list_page([("3", 130)], last=True, count=3)]
    parsed = Source().parse([*raws, b'{"sweep": {"why": "fault"}}'], CAPPED, NOW)
    cover = parsed.coverage
    assert (cover.complete, cover.read, cover.counted, cover.reached_eur) == (True, 3, 3, None)
    assert cover.applied == ("max_total", "min_rating", "must_have:washer", "max_center_km")
    assert parsed.offers[0].stay.amenities == ("Washing machine",), "the site's filter vouches for it"


def test_a_list_cut_short_is_not_everything_and_names_no_price_it_came_to():
    raws = [_list_page([("1", 100), ("2", 120)]), _list_page([("3", 90)]), b'{"sweep": {"why": "time"}}']
    parsed = Source().parse(raws, CAPPED, NOW)
    cover = parsed.coverage
    assert (cover.complete, cover.read, cover.why) == (False, 3, "time")
    assert cover.counted is None, "its first count holds hotels whose price was never checked"
    assert cover.reached_eur is None, "its order holds only within a page"
    assert "its list goes on" in parsed.notes[0]


async def test_the_list_is_turned_to_its_last_page_in_one_visit_and_says_why_it_stopped():
    asked = []

    class Browser:
        async def search(self, source, url, pattern, **kw):
            asked.append(dict(kw, url=unquote(url)))
            return [_list_page([("1", 100)])]

    async def city(*_):
        return 2

    source = Source()
    source._city = city
    raws = await source.fetch(CAPPED, SimpleNamespace(browser=Browser(), net=None, until=None))
    (visit,) = asked
    assert json.loads(raws[-1]) == {"sweep": {"why": "fault"}}, "nobody stopped it: the page asked for no more"
    assert "15~Range*15*0~40" in visit["url"] and visit["scrolls"] == tripcom.SWEEP
    assert visit["enough"]([_list_page([("1", 1)], last=True)]) and not visit["enough"]([_list_page([("1", 1)])])


def test_a_long_list_is_given_the_time_to_be_read():
    ctx = SimpleNamespace(net=None)
    assert deadline(Source(), CAPPED, ctx, 120) == 120 + tripcom.READING_S
    assert deadline(Source(), QUERY, ctx, 120) == 120 and deadline(Source(), CAPPED, ctx, 120, within=90) == 90
