# One bid per contract and side, replacing anchor + scout (2026-12-12)

**Before.** Two orders per contract and side: an **anchor** resting at the old place_bids price, max(fair / markup, fair − max_discount), and a **scout** one cent above the best competing bid, capped at fair − buffer. Scout size tapered from the anchor volume (200) at the anchor price to 0 at fair; the anchor took the rest.

**Decision (the user's call).** The anchors weren't earning their keep. Replace both with one free-floating bid, priced like the scout and sized by the Kelly cap (`2026-12-12-mm-kelly-sizing.md`), which also replaces the scout's linear taper: the Kelly cap already shrinks toward 0 as the price nears fair.

## Choices made in carrying it out

- **The old anchor price is kept as a floor** (`markup`, `max_discount`). The bid never goes below it, and rests there when there is no competing bid, the book is stale, or `follow_book` is off. Without a floor, an empty book would put the bid at the minimum price; on a bids-only exchange that shows retail a YES ask of 98¢, and nothing trades. When competitors sit below the floor, "one above the best" would be a worse visible price than the old anchor already offered. On contracts so cheap that the floor is above the ceiling (fair ≤ about 4¢), the floor wins, as the anchor did.
- **Stale book: fall back to the floor** rather than pulling the bid. The floor is priced off fair value alone, as the anchors were.
- **Fair-value changes reprice at once.** The scout's 200 ms dwell on downward moves exists to ignore book flicker; a wipe or a new model run is not flicker, and the anchors used to move immediately.
- **The wipe fallback moved to the bid:** a bid fully filled, of at least `wipe_min_qty` contracts, is a wipe. A big full fill now means a taker swept a Kelly-sized order, a stronger signal than before.
- **`MM_SCOUTS=0` / `follow_book` off** now means "rest at the floor": the closest match to the old anchors-only mode.
- New prefix `mmb-`. The retired `mma-`/`mms-` stay in `MM_PREFIXES`, so the startup cancel and the watchdog still remove leftovers from before the deploy.
