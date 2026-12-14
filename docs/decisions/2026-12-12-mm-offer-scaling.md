# Offer size scales with price, under the Kelly cap (2026-12-12)

Supersedes the part of `2026-12-12-mm-kelly-sizing.md` that made Kelly the only limit on contracts offered.

**Problem.** Sized by Kelly alone, a single bid could be well over a thousand contracts on a mid-sized account. Most of that size would rest near fair, where the takers are mostly sharps and bots. Retail flow doesn't grow with the size shown, so the extra size mainly adds exposure to informed traders.

**Decision (the user's call).** Each bid offers min(N, Kelly room). N scales linearly with the bid's price: `max_size` (200) at the floor, the old anchor price, down to `min_size` (50) at the ceiling, fair − buffer (6¢). The Kelly cap still limits the total position.

## Choices made in carrying it out

- The "worst" end of the scale is the ceiling `fair − buffer_c`, so it follows the buffer setting instead of a separate number. (The request said 5¢ below fair; the buffer was 6¢ at the time.)
- N limits each order, not the position. A filled bid is topped back up to N while the Kelly room allows, as the anchors were.
- A bid pulled below the floor by the cross, or on a contract whose floor is above its ceiling (fair under 18¢ with the 6¢ buffer), offers `max_size`: those bids sit at the widest edge available.
