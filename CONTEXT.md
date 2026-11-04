# Words of travel-ops

The terms the code and its tests are written in. A module named after one of them is where it lives.

**Kind** — what a search is about: `flights`, `stays` or `ground` (trains, buses, ferries and shared minibuses).
Everything that differs between kinds is in its Kind (`kinds.py`): how a query is read from tool arguments, which
sources answer it, how it is searched, stored and shown, the profile's bars, what a watch says of it. Code that
serves every kind asks the Kind; it does not branch on the name. A new kind is one entry in `KINDS`.

**Source** — one site or public server that answers a query (`sources/`): `fetch` goes to the network, `parse`
turns raw answers into offers without it. A source never fails a search: it gets a status and a reason.

**Query** — what was asked, after the profile filled the gaps: `FlightQuery`, `StayQuery`, `GroundQuery`.

**Search** — one query put to the sources of a kind, merged into cards, stored in memory for 7 days under a
`search_id` whose first letter is the kind. `searches.py` runs it: the same question within 30 minutes is answered
from memory, and a long wait raises `NeedsConfirmation` before anything is sent.

**View** — a stored search filtered, sorted and cut to a shortlist, stamped with the search's id and age. A view
never goes to the network. It starts from the profile's **bars** (max stops, longest leg, min rating, distance
from the centre) unless the caller sets them. `refine_*` tools are views.

**Card** — one thing to choose in a result: a flight itinerary with its fare groups, a stay with its rates, a ride
with its fare. **Offer** — one price for a card, from one seller, with its link and `seen_at`. A stay's card
holds every source's **listing** of one property (`listed_on`): merged by name and place, or added by
`compare_stays`, which looks the property up by name on the other sources.

A stay's **class** (`stars`) is the hotel class a source states. A rate's **site claim** (`site_claims`, `Claim`)
is a discount the site says it gives, against its own struck-through price or the stay's usual price: the site's
word, never a saving. Its **value** (`sort="value"`) is travel-ops' own measure: the price against the median of
stays alike to it (class, or kind for stays other than hotels; rating point; price basis) in the same search, in a
group of at least five. A hotel without a class has no value: a budget chain and a palace would be peers.

**Trip** — flights to the airports near a place and back, and stays there, searched side by side (`trip.py`).

**Watch** — a saved search repeated by `travelops watch run` that alerts when its cheapest offer falls
(`watch.py`). Alerts wait for `watch_alerts`; each is given out once.

**Report** — what each source did in a search: status, reason, notes, requests. A view sums it up in `report`.

**Journal** — what travel-ops did, in `data/journal.sqlite` (`journal.py`): each search, each source **run** (one
source, one date and route) with its report, what its requests met and the answer its parser read, each view, each
tool call, each **outcome** (what the human chose or bought, and paid). `review.py` reads it back into source
health, data quality, price accuracy and use, with alerts; `reparse` runs a kept answer through today's parser.
A run's **tape** is the list of `raw.sqlite` keys of the answers it was served; `replay` plays its fetch and parse
again from it, offline. A **break** is one way a source fails, named by its `cause` (site, budget, network, ours,
shape, config) and a key that stays the same across the runs it spoils.
