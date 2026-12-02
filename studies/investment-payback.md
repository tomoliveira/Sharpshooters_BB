# Investment payback: arena designs vs. merchandise store

Added 2026-12-02. Static snapshot of the options and prices seen in the game on that date. Not recomputed by the daily job.

This ranks the one-off investments mapped so far by how many weeks of their weekly revenue it takes to recover the cost.

## Ranking

Payback is cost ÷ weekly revenue, rounded to the nearest week.

| Rank | Option | Cost | Weekly revenue | Payback (weeks) |
|---|---|---|---|---|
| 1 | Arena design 2 or 3 | $200,000 | $4,762 | **42** |
| 2 | Arena design 4, 5, 6 or 7 | $500,000 | $8,929 | **56** |
| 3 | Arena design 8, 9, 10 or 11 | $1,000,000 | $11,905 | **84** |
| 4 | Merchandise store level 1 (from level 0) | $500,000 | $5,000 | **100** |
| 5 | Merchandise store level 2 (from level 0) | $800,000 | $7,500 | **~107** |
| 6 | Merchandise store level 3 (from level 0) | $1,000,000 | $8,750 | **~114** |
| 7 | Arena design 12 or 13 | $2,000,000 | $15,873 | **126** |
| 8 | Arena design 14 or 15 | $4,000,000 | $23,810 | **168** |

Designs that share a price tier show the same weekly value. Within a tier, the choice is purely about looks.

## Sources

**Arena designs.** Read on the in-game page `play.buzzerbeater.com/sportcity/arena?view=designs` (Arena Design tab) on 2026-12-02, without changing anything. The screenshots are in [assets/arena-designs](assets/arena-designs/):

- The panel header reads "Arena Sponsorship $ 0 / weekly". The team is on Arena design 1, which shows no weekly value.
- Each design card shows its value in the form "$ 4,762 / weekly".
- The price headings are $200,000, $500,000, $1,000,000, $2,000,000 and $4,000,000, each above a group of cards.
- Tom confirmed on 2026-12-02 that the "/ weekly" values are revenue.

**Merchandise store.** Tom read these values in the game on 2026-12-02. The weekly benefit is $5,000 at L1, $7,500 at L2 and $8,750 at L3. Buying from level 0 costs $500k for L1, $800k for L2 and $1M for L3, and you can jump straight from 0 to 3. Those cumulative costs match the Game Manual's per-level costs of $500k, then $300k, then $200k ([Game Manual notes](../references/game-manual.md)).

## Caveats

- **[Inference]** I matched each price to a design group from the page layout, because each heading sits directly above its group. The page's accessibility tree lists the headings separately from the cards, so the layout is the only link between them.
- **No refunds on redesigns.** The Game Manual says redesigns aren't refunded ([Game Manual notes](../references/game-manual.md)). Climbing tiers one step at a time therefore costs the full price of each step. For example, moving from design 2 to design 4 costs $500k for $4,167 more a week, a 120-week payback on that step. Pick the tier you mean to keep.
- **Building maintenance.** The Game Manual notes list "$5k a week maintenance per level" for team buildings, the merchandise store included ([Game Manual notes](../references/game-manual.md)). The payback above uses the store's weekly benefit as Tom read it. **[Inference]** If that figure is gross and maintenance still has to come out of it, the store's net return would be far lower, close to zero at L1. Tom should confirm which one the game shows before buying the store.
- **Weeks vs. seasons.** A season runs 14 weeks but has only 13 Monday payouts ([Season structure](season-structure.md)). **[Inference]** If sponsorship pays out on the Monday reset like merchandise does, divide by 13 to get seasons: about 3.2 seasons for designs 2–3, 4.3 for 4–7 and 6.5 for 8–11.
- **[Inference]** Every arena payback is a whole multiple of 14 weeks (42, 56, 84, 126, 168, which is 3, 4, 6, 9 and 12 seasons). That suggests the game prices designs on a fixed season scale. It's not confirmed.
- **Cash on hand.** The page header showed $356,197 on 2026-12-02. That covers only the $200k design tier.

Related: [Arena expansion payback](arena-expansion-payback.md), [Season structure](season-structure.md).
