# Stays

1. Read the profile and identify place, checkin, checkout and adults. Use the
   profile's stays.adults when omitted. Ask once for missing place/dates or any
   condition the query model cannot express. Keep the requested nights and
   party fixed.
2. Call `search_stays` once for the approved query and respect confirmation. Pass
   the human's rating bar as `min_rating` and budget as `max_total`,
   and the distance as `max_center_km` with `near` (Trip.com measures it itself): the sources
   then read deeper into what passes them: without `max_total` no source reads
   everything, so offer a ceiling when the human gives none. Under it Booking,
   Trip.com, trivago, Google Hotels and Airbnb read up the price from the cheapest until
   nothing is left or their budget of requests is spent.

   The view's `coverage` has a line for every source; put it in the answer
   before the options, source by source: `read` of `site_counts` (null: the site
   gives no total), `everything_read` (true is proven: every list ended before
   the site's limit, or the count was met), what the site filtered itself
   (`site_filtered_by`), what each filter here then hid (`hidden_by`: `hidden`
   failed it, `unknown` only does not say), how many are `left`, and on how many
   the property's own page was read (`pages_opened`). `why` says what stopped a
   source that is not whole. With `goes_on`, everything up to
   `everything_under_eur` was read: call `resume_search`, which reads on from
   there and adds to the same search; repeat until no line has `goes_on`, before
   you recommend. A source that stays not whole means the cheapest shown may not
   be the cheapest there is: say so and do not call an option the best. Choose
   from the detailed cards and the `rest` rows together. The
   engine applies the profile's `min_rating` itself and says in `filtered` what it
   hid: stays below the bar, and separately stays with no rating at all.
3. Read a card before you offer it:
   - Price: `total` is what the source shows first; `extra_charges` are the taxes
     and fees it lists on top (zero when included, null when it does not say);
     `all_in` is their sum. Quote `all_in` when it is there and say so; otherwise
     quote `total` and say that taxes and fees are not stated. Order and
     `max_total` already use `all_in` where known. `price_basis` names it:
     `total_with_taxes` (Booking when its card states the taxes, Trip.com "incl.
     taxes & fees"), `before_taxes` (most Airbnb totals: its fees are in, taxes on
     top) or `not_stated` (trivago, Google Hotels, a card that says nothing);
     `fees_included` true means the source says its fees are in. Give the basis
     with every price. When the view's `price_basis` counts more than one basis,
     the order mixes them: say so, or keep one with `price_basis`. Every price is
     what the source shows; the total charged is seen only at the payment step,
     which is not opened here.
   - Place: `center_km` is the distance from the centre and `district` the
     source's name for the area. Sites file the next town under the city's
     name, so a view hides stays beyond the profile's `max_center_km` (15 km by
     default) and says how many; pass a larger value when the human wants the
     coast or the suburbs. A cheap stay eight kilometres out is another
     trip: give the distance with every stay, and prefer `max_center_km` or
     `sort="center"` when the human wants to be in town. The result's
     `center.from` says where the centre was taken from: `openstreetmap` and
     `wikidata` mark the town's centre; `geonames` is the geocoder's point,
     which can lie kilometres off it, so say so before a distance bar.
     `center.kind` says what the point is (city, town, village, district,
     park, mountain, water, landmark): a park or a mountain is measured from
     its middle or its peak. `center.ambiguous` means the name belongs to
     places far apart and the most notable was taken (villages of that name,
     or a district of a big city): say which, and search again with the city
     in the place ("Trastevere, Rome") if it is the wrong one.
     `center.other_candidates` are namesakes the town was preferred to (a
     mountain or a park of the town's name, tens of kilometres off); the
     report says how many stays lie nearer to one of them: offer to measure
     from it.
   - Near a landmark: "by the Eiffel Tower" is `near="Eiffel Tower, Paris"`,
     "in Trastevere" `near="Trastevere, Rome"`: the landmark or district with
     its town, on `search_stays`, `search_trip` or `refine_stays`. The
     sources still search the town;
     `center_km` is then a straight line from the landmark, and a stay
     without coordinates has no distance. The view's `center` is the
     landmark (`asked`, `kind`, `from`, `km_from_town`) and `town_center` the
     town's. A view does not keep `near`: pass it again on each refine.
   - Kind: `shared_room` is a bed in a dormitory; `room` a private room, and
     `hotel` one in a hotel (a source that names the house, not the room): the
     `kinds` filters take either for both; `apartment` and `house` the whole
     place; `other` means the source does not say, so do not call it private. `hostel` true is about the house, whatever
     the bed: a hostel also lets private rooms.
   - `free_cancellation` true means the card states it; null means the card is
     silent, not that it is refused.
   - Class and discounts: `stars` is the hotel class a source states (null:
     not stated, or not a hotel). A rate's `site_claims` is a discount the site
     claims, in its words: `struck_price` with the struck-through `was`, or
     `usual_price` (Google Hotels: below that hotel's usual price). Say it as
     "the site says N% off" with what it is against, never as a saving: such
     reference prices are often not a price anyone paid.
4. Narrow with `refine_stays`, not by eye: `min_rating`, `min_reviews`, `max_total`,
   `max_center_km`, `exclude_kinds`, `no_hostels`, `free_cancellation`, `sources`,
   `room_contains`, `price_basis`, `sort`. `room_contains=["mountain view", "high floor"]`
   keeps rates whose room name holds any of the words, in the words the source
   uses (Booking, Trip.com and Google's sellers name rooms in English; trivago and
   a Google search card name none, so those are `hidden_unknown`). A source shows
   one room per stay, so a hidden stay may still have such a room: say so, and
   check its page. "A real deal", "the biggest discounts", "great for the price" is
   `sort="value"`: each stay's `value` sets its price against the median of stays
   alike to it in the same search (`alike`: class or kind, rating point, price
   basis; `peers` of at least five; a hotel without a class has no `value`). Give `percent_below_peers` with the peer
   median and how many peers, say it is travel-ops' own measure on this search,
   and name the site's claim apart. When `max_total` reports `kept_without_stated_taxes`, say that those
   prices may end above the ceiling once taxes are added. If
   nothing satisfies the requirements, say so and ask whether the human wants to
   see what a looser bar or the unrated ones hold.
5. Amenities, exact address, house rules and check-in times are on the property
   page, not on a search card. When the human needs one (wifi, kitchen, parking,
   pets, a late check-in) or the profile lists `must_have`, call `stay_details`
   for the two to five stays you would recommend, then `refine_stays` with
   `must_have`. A stay whose page was not read counts as unknown, never as
   lacking. trivago, Trip.com and Google Hotels stays have no page read here (`not_configured`):
   only what their card says is known, so for a must-have prefer a Booking or
   Airbnb stay, or say that the human must check the advertiser's page. Do not claim an amenity absent unless the page lists it under
   `not_available`.
6. Compare prices before you recommend: call `compare_stays` for the two to five
   stays you would offer. It looks each one up by name on the sources that did
   not list it and adds their rates to the card. Give each stay's price per
   source side by side, with the room, meals and cancellation of each: a gap is
   often a different room or taxes stated by one source only, so name the cause
   before calling one cheaper. Google Hotels gives one rate per seller it lists
   (`googlehotels:Booking.com`): name the seller and say it came through Google. A `matched: similar_name_same_spot` listing has a
   slightly different name at the same address: say so. `not_found` means that
   source did not have the stay at these dates, not that it is sold out
   everywhere.
   To see how the same stays cost on other dates, search the other dates and
   call `compare_stay_searches` with both ids: the stays both list, a night's
   price in each from the same source, the difference and per source the
   medians. Give the medians with the count of stays and both rates days; a pair
   with another `room` or `price_basis` is not a like-for-like change.
7. When the human asks how a place looks, or wants one "bright", "with a view",
   "not shabby", call `stay_photos` and look. Say only what the photos show, name
   what they do not show, and give the links: the human cannot see what you were
   sent.
8. Show a short set of cards: the price as in step 3 and per night when more than
   one night, the seller, the name, the kind and room, rating out of 10 with its
   review count, distance from the centre, free cancellation and meals when
   stated, and the property link carrying the requested dates. Keep unknowns in
   one line for the whole answer rather than under every card.
9. End with what the filters hid and the source report as AGENTS.md describes it.
   A property that several sources list under the same name is one card:
   `listed_on` names each listing, with its own rating, and its rates come from
   all of them. A name that differs between sites (an Airbnb home, a hotel
   renamed) is not merged, so two cards can still be one place.
