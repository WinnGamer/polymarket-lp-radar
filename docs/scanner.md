# Scanner and ranking

[Market normalization](../app/polymarket.py) produces reward-market metadata and book measurements. The [cache](../app/scanner/cache.py) maintains separate refresh times for metadata, rewards overlay and books.

- [Filters](../app/scanner/filters.py) apply coarse criteria before expensive measurements and final rating, payout and competition thresholds after measurement.
- [Competition](../app/scanner/competition.py) estimates the maker's share from competing size and configured baselines. Unmeasured and measured-zero books have different baselines.
- [Rating](../app/scanner/rating.py) combines weighted factors with quality penalties. The formula version and thresholds are unchanged in the module split.
- [Ranking](../app/scanner/engine.py) measures high-pool candidates first, then fills gaps among highly ranked markets. Both manual scans and the cached full ranking share the second pass.
- [Presentation](../app/scanner/markets.py) enriches results with event information and deduplicates before display.

Estimated payout is a forecast. Confirmed earnings come from the separate rewards client. See [runtime data and calibration](runtime-data-architecture.md) for TTLs, data sources and retention.
