# PHASE2_BUILD_PLAN.md — пошаговый план строительства Фазы 2 (авто-квотер) и Фазы 3 (AI)

Исполняемый план «что и в каком порядке программировать», когда владелец даёт
go на Фазу 2. Составлен СТРОГО по нашим перенесённым докам Polymarket — каждый
пункт ссылается на источник. Ничего не выдумано сверх доков; всё, что доки не
покрывают, помечено как **SPIKE** (проверка на живом API до основной стройки).

Источники (лежат в репо):
- `PAID_PHASE.md` — SDK / кошелёк / релейер / CTF / контракты / ключи.
- `PAID_PHASE_API_DETAILS.md` — WS-каналы, rate limits, tick grid, скоринг,
  таксономия ошибок, рестарты движка, dual heartbeat. (= дамп docs.polymarket.com)
- `PAID_PHASE_FEASIBILITY.md` — вердикт, риски, рекомендованный путь.
- `docs/polymarket-api-facts.md` — проверенные живьём форматы reward-эндпоинтов.
- `PLAN.md` §4 (архитектура), §7 (псевдокод квотера), §9 (ключи — Вариант Б).

---

## Нулевые принципы (нарушать нельзя)

> **SECURITY CORRECTION 2026-07-16:** прежний вывод, что L2
> `key/secret/passphrase` способны создавать новые ордера без signer, неверен.
> L2 credentials подписывают HTTP-запрос, но каждый новый ордер отдельно требует
> EIP-712/POLY_1271-подпись owner/session signer. До подтверждения безопасного
> session signer пользовательский `/wallet` и мультиюзерный auto-quoter
> заблокированы. Начат только owner-only тест на отдельном малом кошельке.

1. **Детектор Фазы 1 не трогаем.** Quoter — отдельный процесс; read-only пути
   остаются как есть (FEASIBILITY §Низкий риск: «модульность уже заложена»).
2. **Owner-only spike:** отдельный тестовый signer + L2 credentials; жёсткий
   лимит капитала и dry-run по умолчанию. Пользовательские приватные ключи
   сервер не принимает. Production-модель — ограниченный session/remote signer,
   только после отдельного live-spike и проверки отзыва/прав.
3. **Порядок capital-safety:** paper-trade → 1 рынок на min_size → risk manager
   → мультирынок (FEASIBILITY §Рекомендованный путь). Пропускать ступени нельзя.
4. **Heavy work никогда не в одном loop с heartbeat** — урок Фазы 1
   (concurrent_updates + вынос overlay из refresh-лока). Heartbeat-задачи
   высокоприоритетны и изолированы (PAID_PHASE §Heartbeat).

---

## Кто что решает (чтобы не путаться)

- **Только на владельце (блокируют старт кода):** стартовый капитал; риск-лимиты;
  осознанное принятие экономического риска (первые тесты могут уйти в минус —
  это by design); позже — модель монетизации; юридический дисклеймер перед
  платным запуском.
- **Dev-задачи (закрывает разработчик кодом/тестом, владельцу делать нечего):**
  все SPIKE-и Stage A (S2 funder, S3 heartbeat-период, S4 oas), мультиюзер-
  архитектура, neg-risk (в ранних фазах просто НЕ квотим neg-risk), обработка
  fill'а и отключённого ключа.
- **Уже решено/подтверждено:** модель ключей + онбординг (S1, живой UI); юзер
  пополняет ОДИН Polymarket-баланс напрямую (Deposit → Card/крипта); капитал на
  юзера = юзер сам задаёт бюджет, бот квотит `min_size`.

## Stage 0 — Решения владельца (гейт всей фазы; не код)

Из PAID_PHASE §Open questions / FEASIBILITY §Блокеры:
- [ ] **Стартовый капитал** (рекомендация дока: сумма, которую не жалко потерять целиком).
- [ ] **Риск-лимиты:** макс. капитал на рынок / суммарная экспозиция / стоп-лосс / условия kill-switch.
- [ ] **Принятие риска** — явное «ок» на возможный минус в первых тестах (by design).
- [ ] **(позже) Монетизация** + **юридический дисклеймер** перед платным запуском.

## Stage A — SPIKE-проверки на живом API (3–5 дней; гейт архитектуры)

Маленькие одноразовые скрипты/проверки, ДО основной стройки. Каждый закрывает
вопрос, на котором может развалиться дизайн. **Это dev-задачи, НЕ решения
владельца** — их закрывает разработчик кодом/тестом при написании квотера,
владельцу тут делать нечего (единственные решения владельца — в Stage 0).

- [ ] **S1 (КРИТИЧЕСКИЙ, ПЕРЕОТКРЫТ 2026-07-16). Подпись ордера.** UI-проверка
  2026-07-08 доказала только создание L2/Builder credentials, но не возможность
  создавать новые подписанные ордера без signer. Актуальный официальный
  `py-clob-client-v2` требует signer и для L2 client initialization, и для
  `create_order`; Deposit Wallet docs требуют owner либо session signer.
  Следующий гейт: owner-only `auth` → минимальный `live` post-only+cancel, затем
  отдельный spike session signer с проверкой scope/revoke. Историческое,
  ошибочное обоснование ниже оставлено только для аудита:
  Прошли онбординг на свежем тестовом аккаунте
  (Settings → Builders → Create Builder Profile → «Enable Trading» модалка).
  Модалка явно показывает **3 разовых шага**, каждый со своей подписью
  кошельком: **Deploy Wallet** (деплой кошелька) → **Enable Trading** — «**Sign
  a message to generate your API keys**» (ОДНА разовая подпись, порождающая
  L2 key/secret/passphrase) → **Approve Tokens** (WALLET-batch апрув на
  ВСЕ рынки разом — не по каждому рынку отдельно, ERC-1155
  `setApprovalForAll` покрывает общий CTF-контракт). Все три — юзер делает
  сам в своём кошельке; ключ на наш сервер не попадает. Только после этого
  открывается кнопка получения самих key/secret/passphrase. Подтверждает
  «Вариант Б» буквально: пример SDK с `key=PRIVATE_KEY` — это именно шаг
  «Enable Trading» (деривация ключей), не постоянное требование для
  постановки ордеров. Полное описание — `PAID_PHASE.md` §"Onboarding —
  confirmed live". Разработчиков спрашивать не понадобилось.
- [ ] **S2 (dev-спайк, НЕ задача владельца). Нужен ли `funder`-адрес вообще.**
  Уточнено с владельцем (2026-07-08): у юзера **один** Polymarket-баланс, он его
  пополняет напрямую (Deposit → Card/крипта, instant) — никаких «трёх адресов»
  на стороне юзера нет, это одна учётка. Значит вопрос чисто кодовый: требует ли
  `py-clob-client-v2` явный `funder=deposit_wallet`, или **выводит его сам** из
  API-ключей / связанной учётки. Тест: создать `ClobClient` только с `ApiCreds`
  (без явного funder) и попробовать `create_and_post_order`. Если funder всё же
  нужен — снять его из `GET /balance-allowance` или ассоциированного адреса
  учётки, а НЕ спрашивать у юзера (у него всё в одном балансе). Владельцу тут
  делать нечего.
- [ ] **S3. Период REST-heartbeat.** PAID_PHASE §Heartbeat: «~5s cadence — safe
  upper bound until re-confirmed». Подтвердить фактическое окно на живом
  `POST /heartbeats` (ставим ордер, перестаём слать, замеряем когда отменит).
- [ ] **S4. `oas` на целевых рынках.** `GET /clob-markets/{condition_id}` →
  поле `oas` (min order age) + `itode` (taker delay) (API_DETAILS §3;
  api-facts §oas). Снять реальные значения для daily Up/Down рынков.

## Stage B — Фундамент (~1 неделя, параллельно со Stage A)

- [ ] **B1. Хранилище секретов.** Таблица creds (Fernet-шифрование, ключ в
  `.env` дроплета; PLAN §9: «зашифрованы, не логируются»). Никогда не пишутся
  в логи/scan_log/бэкапы.

  **Обновление 2026-07-18:** owner выбрал hosted time-limited session signer
  для owner-account-first beta и явно принял временный custodial-риск.
  Реализованы `phase2_session_signers` schema v6, Fernet vault с отдельным
  master key, on-chain TTL/revoke и balance-cap gate. Приватный session key не
  принимается сообщением Telegram: он генерируется внутри Helsinki и хранится
  только как шифротекст. Мультиюзерный rollout ещё закрыт.
- [ ] **B2. `/wallet` онбординг в боте.** Инструкция юзеру — точный флоу,
  подтверждённый живым UI (см. S1 / `PAID_PHASE.md` §Onboarding): (1) Settings
  → Builders → Create Builder Profile (любое имя); (2) API keys → Create New →
  пройти модалку «Enable Trading» (Deploy Wallet → Enable Trading-подпись →
  Approve Tokens, 3 разовые подписи своим кошельком); (3) скопировать
  **apiKey / secret / passphrase** (точные имена полей подтверждены живой
  модалкой «View API Details», 2026-07-08) — вставить в бота; (4) рекомендовать
  включить Settings → Trading → **Auto-redeem wins** (одноразовый тумблер,
  дальше выигрыши редимятся автоматически без бота). Юзер вводит ТОЛЬКО эти 3
  поля — `funder`-адрес (если SDK его вообще требует) бот добывает сам, не
  спрашивая юзера (см. S2). Валидация: тестовый L2-запрос
  (`GET /balance-allowance`, API_DETAILS §6). Сообщение-ликбез: приватный ключ
  юзера НИКОГДА не вводится в бота — только то, что получено после модалки
  (PAID_PHASE §Key model).
  **Два подтверждённых UX-требования (модалка View API Details):**
  (1) secret/passphrase показываются ОДИН раз («you won't be able to see them
  again») → в инструкции явно «скопируй все 3 сразу»; потерял → Create New.
  (2) Polymarket может отключить ключ при утечке (у ключа есть `Status`) →
  бот должен ловить auth-отказ, снимать ордера юзера, ставить на паузу и
  уведомлять (см. E5), а не спамить ошибками.
- [ ] **B3. PostgreSQL.** Отдельный контейнер в compose (PLAN §5: SQLite →
  Postgres для Фазы 2). Таблицы: users-creds, orders, fills, positions,
  quoter_log. SQLite детектора не трогаем (или мигрируем позже отдельно).
- [ ] **B4. Каркас quoter-процесса.** Отдельный сервис в docker-compose
  (PLAN §4G: «api + bot + scanner + quoter + postgres»), свой healthcheck по
  тому же паттерну heartbeat-файла, что у Фазы 1 (DEPLOY.md §5).

## Stage C — Paper-trading Quoter (~1.5–2.5 недели; ноль капитала)

FEASIBILITY §Путь п.1: вся логика против живого стакана БЕЗ реальных ордеров.

- [x] **C1. WS Market-channel клиент.** URL/subscribe из API_DETAILS §1:
  `wss://ws-subscriptions-clob.polymarket.com/ws/market`, подписка по
  `assets_ids`, **`custom_feature_enabled: true`** (иначе не будет
  `market_resolved`!). PING каждые 10с. Reconnect с ресабскрайбом.
- [ ] **C2. Adjusted midpoint.** Скоринг идёт от **size-cutoff-adjusted
  midpoint**, не от raw mid (API_DETAILS §4). Реализация: игнор dust-уровней
  ниже size-cutoff при расчёте mid (PLAN §7 псевдокод). Точный cutoff — снять
  на живом стакане (мини-SPIKE внутри C2).
- [ ] **C3. Логика котирования.** Двусторонние GTC внутри `max_spread`;
  `target_spread` = главный рычаг (PLAN §7). Правила из доков:
  - тише = квадратично больше очков (S(v,s) = ((v−s)/v)²·b);
  - mid в [0.10, 0.90] — одна сторона скорит на 1/3; вне — двусторонность
    ОБЯЗАТЕЛЬНА (API_DETAILS §4);
  - **не дёргать ордера** — `b`-множитель растёт с возрастом, `oas` сбрасывается
    при переставлении (PAID_PHASE §oas: «reposition только если спред вышел за
    max_spread»).
- [ ] **C3a. Обработка исполнения (fill) — ЯДРОВОЕ, не опция.** Когда одну
  сторону выкупают, её resting-размер падает ниже `min_size` → эта сторона
  перестаёт скорить (в [0.10,0.90] остаток скорит на 1/3; на экстремумах
  односторонний = 0), и у тебя появляется **позиция** (инвентарь). Бот должен:
  1. **Восстановить двусторонность** — переставить съеденную сторону обратно на
     ≥`min_size`. Элегантно: если выкупили bid (ты купил Yes) — выставляемый ask
     на продажу этих же шер одновременно возвращает двусторонность И разгружает
     инвентарь (естественный MM-цикл).
  2. **Учесть 2 подвоха** (почему нельзя тупо переставляться): (а) новый ордер
     сбрасывает `oas` → окно без скоринга, пока не проживёт oas; (б) fill часто
     = сигнал adverse move (информированный поток) → иногда правильнее уйти
     (pull-on-signal, **E3a** — счётчик собственных fill'ов, ниже), а не
     переставляться под серию выкупов.
  Точные пороги («переставить vs уйти», насколько смещать) — НЕ угадываем,
  настраиваем на данных paper-прогона (C5) + risk manager (E2/E3a). В paper-режиме
  просто моделируем: fill → как бы отреагировали → лог. Источник fill-событий —
  User-channel (D6), в paper — симуляция по стакану.
- [ ] **C4. Paper-исполнение.** Логировать would-be ордера в quoter_log;
  симулировать скоринг по формуле §4; сверять с живым `GET /order-scoring`
  логикой (критерии: live + min_size + в спреде + прожил oas).
- [ ] **C5. Метрика выхода.** Неделя paper-прогона: сколько бы заскорили,
  какой est-payout vs детекторский прогноз. Гейт на Stage D.

## Stage D — Live minimal: один рынок, копейки (~1–1.5 недели)

FEASIBILITY §Путь п.2: цель — проверить механику на реальных деньгах, НЕ заработать.

Owner-only параметры первого LP-теста (2026-07-16): непосредственно перед
запуском выбрать актуальный top-rated рынок среди `min_size = 20`, после risk
gates; максимум 20 shares на ордер, один рынок. При цене около 0.50 один ордер
стоит ~$10, двухсторонняя пара — ~$20, поэтому старый spike-cap $5 был
неквалифицирующим и заменён на жёсткий cap $20 рабочего капитала.
Выбранный Apple market входит в `negRisk=true` event: live-spike обязан получить
явный `--neg-risk`, повторно прочитать metadata по token ID и fail-closed
остановиться при несовпадении; `PartialCreateOrderOptions(neg_risk=True)`
передаётся в order builder явно.
Перед любым live-order spike также fail-closed проверяет официальный
`GET https://polymarket.com/api/geoblock`: продолжение разрешено только при
явном `blocked=false`. Phase 1 detector может работать в любом регионе, но
signer/order executor должен исполняться из разрешённой юрисдикции владельца.
Owner-only mechanical spike (2026-07-16, Finland): CLOB принял post-only BUY
`20 @ 0.53`; fill не было, баланс остался 26 pUSD. Первый cancel выявил SDK V2
контракт `cancel_order(OrderPayload(orderID=...))` вместо строки; аварийный
`cancel_all()` оставил 0 открытых ордеров, после чего wrapper и regression-test
были исправлены. Любой live-run сохраняет `cancel_all()` как последний fallback.
Повторный typed-cancel прошёл штатно. Затем двухсторонний scoring-spike выставил
post-only BUY YES `20 @ 0.53` и BUY NO `20 @ 0.46` (всего $19.80), поддерживал
heartbeat каждые 5 секунд и после 40 секунд получил `scoring=true` для обеих
заявок. Fill не было; batch-cancel оставил 0 открытых ордеров и 26 pUSD.

- [ ] **D1. Order-клиент.** `create_and_post_order` c GTC + **`postOnly:true`**
  (гарантия maker; API_DETAILS §3) + `builder_code` (bytes32, нативное поле V2 —
  ВСЕГДА; PAID_PHASE §Placing). Тик-сетка: `get_tick_size(token_id)` перед
  постановкой; выравнивание цены к тику.
- [ ] **D2. Dual heartbeat.** ДВА механизма (PAID_PHASE §Heartbeat, API_DETAILS
  §5): WS `PING` 10s (сокет) + REST `POST /heartbeats` (ордера; период из S3).
  Отдельные высокоприоритетные задачи, изолированные от тяжёлой работы.
- [ ] **D3. Таксономия ошибок.** Ровно по API_DETAILS §5: transient
  (429 backoff; **425 = рестарт движка** retry 1s→30s; 503 cancel-only /
  post-only) vs terminal (crosses book → reprice; tick rule → round; size min →
  raise; balance/allowance → sync). **После рестарта — 2 мин post-only режима**:
  re-post только с postOnly:true.
- [ ] **D4. `tick_size_change` обработчик.** Крест 0.04/0.96 → биржа отклоняет
  старые ордера → cancel_market_orders + refetch tick + re-post (PAID_PHASE
  §tick_size_change).
- [ ] **D5. `market_resolved` обработчик.** Немедленно cancel все resting-ордера
  рынка (PAID_PHASE §Resolution). Redeem НЕ делаем — юзер сам (Вариант Б).
- [ ] **D6. User-channel WS.** Подписка по condition_id с L2 auth (API_DETAILS
  §1); события `order`/`trade` (статусы MATCHED→MINED→CONFIRMED/FAILED — только
  CONFIRMED/FAILED терминальны) → учёт fills/позиций в Postgres.
- [ ] **D7. Kill-switch `/panic`.** `cancel_all()` + стоп цикла (PLAN §6).
  Плюс автостоп при недоступности heartbeat (если сами не можем слать — выходим).
- [ ] **D8. Прогон 24ч на 1 рынке**, min_size, замер: rewards получено vs
  потери на fills vs комиссии. Гейт на Stage E/масштаб. Выбор рынка: FEASIBILITY
  предлагает daily Up/Down (Reward=1 = копейки на кону) как дешёвую ПЕСОЧНИЦУ
  для проверки механики — но владелец верно отметил, что Up/Down волатильны
  (adverse selection), поэтому это НЕ фарм-стратегия, а только тест; допустим и
  другой спокойный low-competition рынок с малым пулом — критерий «терять почти
  нечего», не «Up/Down обязательно».

## Stage E — Risk Manager (до любого масштабирования!)

FEASIBILITY §Путь п.3: «без него adverse selection незаметно съест банк».

- [ ] **E1. Лимиты.** Из Stage 0: max капитал/рынок, max суммарная экспозиция.
  Проверка перед каждой постановкой (maxOrderSize = balance − резерв открытых;
  API_DETAILS §3).
- [ ] **E2. Inventory rebalance.** Перекос YES/NO → смещение котировок, чтобы
  выкупали обратно (PLAN §4B). Данные: Data API `GET /positions` + User-channel.
- [ ] **E3. Pull-on-signal.** Всплеск объёма / крупный ордер в книге → снять
  котировки превентивно (PLAN §4B: «реагировать на конкретный тейк невозможно —
  матчинг атомарный, уходить заранее»).
- [ ] **E3a. Cooldown по счётчику собственных fill'ов (решение владельца,
  2026-07-11).** E3 реагирует на сигнал В КНИГЕ (у других), но можно словить
  однобокую позицию и без внешнего сигнала — просто съедая бид кусками
  подряд, без единого встречного fill'а на аске (классический сценарий: съели
  → C3a тут же переставил на `min_size` → снова съели → снова переставил →
  ×5–10, инвентарь только растёт). Это отдельный триггер, реагирующий на
  ИСТОРИЮ СВОИХ ЖЕ fill'ов, а не на книгу:
  - Бот держит по каждому рынку счётчик `same_side_fill_streak` — сколько раз
    подряд съели одну сторону (напр. bid) без единого fill'а на противоположной
    (ask) между ними. Любой fill на противной стороне сбрасывает счётчик в 0.
  - **Порог (владелец): `streak ≥ 3` за скользящее окно `10 мин`** → триггер.
  - **Реакция при триггере:** НЕ переставлять съеденную сторону снова сразу
    (в отличие от обычного C3a-цикла) — полностью снять котировки с этого
    рынка на **cooldown `15–30 мин`** (owner: точное значение внутри диапазона
    — тюнить на paper-прогоне C5, как и остальные пороги risk manager'а), затем
    вернуться и переоценить рынок с нуля (заново снять competition/mid — за
    cooldown ситуация может измениться).
  - Счётчик и cooldown — **per market**, не глобально: серия выкупов на одном
    рынке не должна тормозить квотер на остальных.
  - Источник событий — тот же fill-стрим что и в C3a (User-channel WS, в
    paper-режиме — симуляция по стакану); реализуется в одном месте с C3a.
- [ ] **E4. Stop-loss / дневной лимит потерь** (порог из Stage 0) → авто-`/panic`.
- [ ] **E5. Отказ/отключение ключа юзера.** Polymarket может отключить CLOB-ключ
  (подтверждено модалкой: «if it leaks, may disable it», у ключа есть `Status`);
  ключ может и протухнуть/быть отозван юзером. Бот должен ловить L2-auth-отказ
  → снять ордера этого юзера (`cancel_all` его creds), пометить его квотер на
  паузу, уведомить в Телеграм с инструкцией пере-ввести ключи через `/wallet`.
  НЕ спамить ретраями на мёртвом ключе.

## Stage F — Дашборд заработка (после стабильного D+E)

PLAN §6.1 — реализуется вместе с авто-фармом (решение владельца).
- [ ] `/rewards` (история), `/earnings` (live за день, по рынкам + % пула),
  `/pnl` (net = rewards − потери fills − fees), `/positions`.
  Эндпоинты: `/rewards/user`, `/rewards/user/markets`, `/rewards/user/total`,
  `/rewards/user/percentages` (PAID_PHASE §Rewards endpoints; L2 auth).
- [ ] **Монетизация/биллинг** — только когда авто-фарм стабилен (решение
  владельца, PLAN §Фаза 1.5): Stars / крипта / Stripe — открытый вопрос §11.

## Stage G — Фаза 3: мультирынок + AI Advisor

- [ ] **G1. Мультирынок.** Аллокация капитала по рынкам (детектор уже ранжирует),
  E-лимиты соблюдаются суммарно. Динамический пул рынков: `new_market` /
  `market_resolved` события (API_DETAILS §1).
- [ ] **G2. AI Advisor.** `/aikey` (шифрование как B1), `/advice`, `/fair` — по
  готовому промпт-шаблону PLAN §5C (структурированный вывод `FAIR:`/`CONFIDENCE:`,
  дисклеймер «мнение выбранной модели, ответственность на клиенте»).
- [ ] **G3. Адаптивный target_spread** — по накопленной статистике quoter_log
  (какой спред даёт лучший net с учётом fills).

---

## Архитектура процессов (итоговая, PLAN §4G)

```
docker-compose:
  bot        — Телеграм-UI (Фаза 1 + /wallet, /farm, /panic, дашборды)
  scanner    — детектор Фазы 1 (как есть, read-only)
  quoter     — Stage C/D/E цикл: WS-каналы + постановка/отмена + risk manager
  postgres   — creds (шифр.), orders, fills, positions, quoter_log
```
- bot ↔ quoter: команды через Postgres (таблица заданий) или локальный API
  (FastAPI по PLAN §5) — решить в B4 (простейшее, что работает: таблица).
- Каждый сервис — свой heartbeat-файл + healthcheck (паттерн DEPLOY.md §5),
  watchdog расширяется на оба.

## Rate-limit бюджет (API_DETAILS §2 — мы глубоко под лимитами)

| Наша нагрузка | Лимит |
|---|---|
| Постановка/отмена: единицы в минуту на рынок (без агрессивного churn — §oas) | POST /order 5,000/10s |
| /books батч детектора: 1–2 req/цикл | 500/10s |
| Relayer НЕ используем в цикле (Вариант Б) | 25/мин — неважно |

## Чего НЕ делаем (зафиксировано, чтобы не расползтись)

- НЕ трогаем приватные ключи, НЕ делаем auto-redeem/merge/split — юзер сам
  (PAID_PHASE §Key model, §CTF — вне цикла фарма).
- НЕ онбордим кошельки через SDK — юзер сам на polymarket.com (API_DETAILS §7:
  сайт сам деплоит кошелёк и даёт approvals).
- НЕ квотим Geopolitics (feesEnabled=false → нет LP-ревордов; PAID_PHASE §Fees).
- НЕ квотим neg-risk рынки в ранних фазах (отдельный NEG_RISK_EXCHANGE контракт,
  свой апрув-вопрос; вернёмся после стабильных Stage D/E — Stage G).
- НЕ cancel-and-replace на каждый тик мидпойнта (сброс oas/b; §oas).

## Stage C implementation checkpoint (2026-07-16)

`phase2/quoter.py` — первый owner-only paper-quoter. Он принципиально read-only:
не читает signer/CLOB secrets и не имеет live-режима. Реализовано: один рынок,
две BUY-стороны YES/NO, hard caps 20 shares / $20, сверка condition/token/outcome,
двух источников reward metadata, `neg_risk`, tick/post-only и reward-zone gates;
paper state machine `PLACE/HOLD/REPLACE`, сохранение возраста до `moas`, JSONL
лог и heartbeat-файл. Midpoint пока является консервативной paper-аппроксимацией:
лучшие dust-уровни меньше `rewards.min_size` игнорируются; точный внутренний
size-cutoff Polymarket публично не раскрывает, поэтому перед live auto-reprice
нужна эмпирическая сверка с `/order-scoring`.

Живой трёхцикловый paper-run на Claude market дал ожидаемое
`PLACE → HOLD → HOLD`, капитал $19.80 и `would_score=true` на 30-й секунде. Это
закрывает каркас C3/C4, но не C1 (WS), C2 empirical cutoff и недельный gate C5.

Запуск одного безопасного цикла:

```powershell
python -m phase2.quoter --condition-id <condition> `
  --yes-token-id <yes> --no-token-id <no> --cycles 1
```

`--cycles 0` работает до SIGINT/SIGTERM; это всё ещё paper-only.

`phase2/market_ws.py` закрывает C1: публичная подписка на оба asset ID с
`custom_feature_enabled:true`, отдельный текстовый `PING` каждые 10 секунд,
PONG-timeout, reconnect 1→30s с автоматическим resubscribe, фильтрация чужих
market/assets и поддержка batch snapshot. `tick_size_change` переводит paper
state в `KILL_REPRICE`, `market_resolved` — в `KILL_RESOLVED`. Public stream не
знает нашу позицию в очереди, поэтому fill-модель намеренно сообщает только
`PULL_POSSIBLE_FILL`, когда trade/best ask достигает виртуального BUY; это
stress-сигнал, не утверждение о реальном fill. Подтверждение реальных fill позже
идёт только из authenticated User channel (D6).

Read-only smoke на выбранном рынке: 12 секунд, 64 события, 2 PONG, 0 reconnect,
0 possible fill, итог `HOLD`. Запуск:

```powershell
python -m phase2.market_ws --condition-id <condition> `
  --yes-token-id <yes> --no-token-id <no> --seconds 30
```

`phase2/user_ws.py` — read-only фундамент D6 для authenticated User channel. Модуль
подписывается по `condition_id` с L2 credentials, принимает `order` и `trade`, ведёт
локальное состояние ордеров и меняет inventory только после терминального статуса
`CONFIRMED`. Повторный `CONFIRMED` идемпотентен, `FAILED` не меняет inventory,
неатрибутированный maker fill закрывается fail-closed. Partial fill немедленно даёт
сигнал снять остаток ордера. Risk state ограничивает абсолютную позицию 20 shares и
net cost $20; три fill подряд в одном направлении за 10 минут включают kill/cooldown
на 15 минут. После kill последующие обычные события не могут вернуть состояние в
`HOLD`.

Клиент отправляет текстовый `PING` каждые 10 секунд, контролирует PONG, переподключается
с backoff 1→30 секунд и повторно подписывается. Логи редактированы: API key, secret и
passphrase не выводятся. Read-only auth smoke из Финляндии: 12 секунд, 2 PONG,
0 reconnect, 0 fills, итог `HOLD`; ордера не создавались и средства не затрагивались.

```powershell
python -m phase2.user_ws --condition-id <condition> --seconds 30
```

`phase2/reconcile.py` добавляет fail-closed REST gate при старте и после каждого
reconnect. Пока WS уже подписан и буферизует новые события, gate читает все страницы
`GET /data/orders` и `GET /data/trades` по condition ID, а также текущие позиции
Deposit Wallet через Data API `GET /positions`. Позиции становятся авторитетным
inventory baseline; подтверждённые trade ID помечаются обработанными, поэтому
последующий WS-дубликат не удваивает inventory. Любой resting order, незавершённый
trade, выход ответа за market scope, конфликтующий duplicate ID или malformed ответ
останавливает процесс. Это намеренно строже будущего рабочего режима: неизвестный
resting order нельзя автоматически считать нашим.

Живой read-only reconciliation smoke из Финляндии: `0 orders / 0 trades / 0 positions`,
затем 2 PONG User WS, 0 reconnect, итог `HOLD`; POST/DELETE не выполнялись.

Один REST gate ещё не закрывает D6 целиком: нужен durable реестр и согласованный цикл
cancel → settlement → stable snapshots перед автоматическим resume. До полного цикла
любой неоднозначный reconnect остаётся kill, а не resume.

### Durable state checkpoint (2026-07-16)

`phase2/store.py` реализует отдельное SQL-хранилище Phase 2 через SQLAlchemy Core;
SQLite и таблицы Free-бота не меняются. Production dialect — PostgreSQL через Psycopg
3. Таблицы: `phase2_orders`, `phase2_trades`, `phase2_fills`, `phase2_positions`,
`phase2_reconciliation_runs`, `phase2_checkpoints` и версия схемы. Денежные, price и
size-поля хранятся как `NUMERIC(38,18)`, не float. Credentials намеренно отсутствуют:
owner-only signer остаётся во внешнем защищённом env; мультиюзерное шифрование B1/B2
не разрешено этой итерацией.

User WS сначала восстанавливает известные order ID, applied trade ID, позиции и
активный fill-streak cooldown из БД. Каждый `order`/`trade` записывается одной
транзакцией; ошибка записи → `KILL_PERSISTENCE_FAILED`. Reconciliation также
транзакционно заменяет позиции и пишет checkpoint. `safe_resume=true` появляется
только после двух подряд одинаковых safety-critical snapshots; market-value/PnL поля
в fingerprint не входят, а order size/status, trade lifecycle и inventory входят.
Изменение второго snapshot сбрасывает стабильность и даёт
`KILL_RECONCILIATION_UNSTABLE`.

CLI теперь требует `PHASE2_DATABASE_URL`; для production ожидается URL вида
`postgresql+psycopg://...`. Локальный read-only durable smoke на изолированной SQLite
БД: два одинаковых чистых snapshot, `stable_count=2`, `safe_resume=true`, затем User
WS `HOLD`; торговых запросов не было. Это закрывает durable foundation B3/D6, но не
сам Postgres service/deploy B3 и не автоматический cancel/settlement/resume D7.
SQL schema отдельно проверена на настоящем временном PostgreSQL 16 на droplet: 7
таблиц, первый checkpoint `safe_resume=false`, второй идентичный — `true`; контейнер
работал без опубликованного порта и был удалён вместе с временной Docker network после
smoke. Production Free-бот к этой БД не подключался.

### Controlled recovery checkpoint (2026-07-16)

`phase2/recovery.py` реализует pause → classify → cancel → settlement → stable resume.
Автоматически отменяются только order ID, уже известные durable registry; любой
неизвестный resting order даёт `KILL_RECOVERY_UNKNOWN_ORDERS` и не затрагивается.
Известные ID отменяются `DELETE /orders` батчами ≤1000, но ответ `canceled` не считается
истиной сам по себе: controller повторно читает REST до исчезновения orders. Pending
trade удерживает `RECOVERY_WAIT_SETTLEMENT`; partial/неуспешная отмена повторяется из
следующего snapshot; общий timeout даёт `KILL_RECOVERY_TIMEOUT`.

Даже persisted `safe_resume=true` не сокращает гейт: нужны два одинаковых чистых
snapshot именно в текущем запуске. Любая существующая позиция пока даёт
`PULL_RECONCILED_POSITION`, а не автоматический resume — inventory rebalance Stage E
ещё не реализован. Реальный cancel дополнительно закрыт точной env-фразой
`PHASE2_RECOVERY_CANCEL_CONFIRMATION=I_ACCEPT_ORDER_CANCELLATION`; без неё найденный
известный order даёт `KILL_RECOVERY_CANCEL_REQUIRED`.

Живой clean-account smoke из Финляндии: 2 snapshot, `safe_resume=true`, User WS
`HOLD`, `cancel_attempts=0`. Затем выполнен owner-only live batch-cancel smoke на
активном NVIDIA negRisk reward market (`min_size=20`, competition=0): один post-only
BUY YES `20 @ 0.02` (максимальный notional $0.40) сначала записан в durable registry,
после чего controller сделал один batch `DELETE /orders`. Результат: 3 snapshot
(open → clean → clean), `safe_resume=true`, emergency fallback не понадобился,
`0 open orders / 0 trades / 0 positions`, collateral `26.000000 → 26.000000`.
Отложенная повторная проверка через 10 секунд дала те же нули и баланс. Fill не было.

Перед live smoke закрыт дополнительный settlement-gap: новый `CONFIRMED` trade,
которого не было в hydrated durable ledger на старте recovery, теперь даёт
`PULL_RECOVERY_NEW_CONFIRMED_TRADE` даже если Data API positions ещё показывает ноль.
Это не позволяет position-indexing lag ошибочно открыть resume. Controlled recovery
механически проверен, но до inventory manager и общего quoter loop остаётся pre-live
gate, не разрешение непрерывного фарма.

## Definition of Done по фазе

Фаза 2 «стабильна» (гейт для биллинга и Фазы 3), когда: ≥2 недели живого фарма
на 1–3 рынках без ручных вмешательств; net (rewards − fills − fees) измерен и
положителен или осознанно принят; kill-switch и рестарты движка отработали в
бою; дашборды показывают цифры, сходящиеся с polymarket.com.
