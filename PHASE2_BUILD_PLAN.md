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

1. **Детектор Фазы 1 не трогаем.** Quoter — отдельный процесс; read-only пути
   остаются как есть (FEASIBILITY §Низкий риск: «модульность уже заложена»).
2. **Вариант Б:** приватный ключ юзера НИКОГДА не попадает на сервер. Только
   L2 creds (key/secret/passphrase), зашифрованные Fernet, не логируются
   (PAID_PHASE §Key model; PLAN §9).
3. **Порядок capital-safety:** paper-trade → 1 рынок на min_size → risk manager
   → мультирынок (FEASIBILITY §Рекомендованный путь). Пропускать ступени нельзя.
4. **Heavy work никогда не в одном loop с heartbeat** — урок Фазы 1
   (concurrent_updates + вынос overlay из refresh-лока). Heartbeat-задачи
   высокоприоритетны и изолированы (PAID_PHASE §Heartbeat).

---

## Stage 0 — Решения владельца (гейт всей фазы; не код)

Из PAID_PHASE §Open questions / FEASIBILITY §Блокеры:
- [ ] **Стартовый капитал** (рекомендация дока: сумма, которую не жалко потерять целиком).
- [ ] **Риск-лимиты:** макс. капитал на рынок / суммарная экспозиция / стоп-лосс / условия kill-switch.

## Stage A — SPIKE-проверки на живом API (3–5 дней; гейт архитектуры)

Маленькие одноразовые скрипты, ДО основной стройки. Каждый закрывает вопрос,
на котором может развалиться дизайн.

- [x] **S1 (КРИТИЧЕСКИЙ). Подпись ордера без приватного ключа — РАЗРЕШЕНО живой
  проверкой UI (2026-07-08).** Прошли онбординг на свежем тестовом аккаунте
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
- [ ] **S2. Источник `funder`-адреса.** `funder=deposit_wallet` обязателен в
  клиенте, а пример получает его через relayer с приватным ключом
  (`get_expected_deposit_wallet()`); у нас ключа нет → адрес даёт юзер при
  онбординге `/wallet` (Address из Builders-страницы — детерминированный,
  виден юзеру сразу после Create Builder Profile). Проверить, что этого
  достаточно для постинга.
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
- [ ] **B2. `/wallet` онбординг в боте.** Инструкция юзеру — точный флоу,
  подтверждённый живым UI (см. S1 / `PAID_PHASE.md` §Onboarding): (1) Settings
  → Builders → Create Builder Profile (любое имя); (2) API keys → Create New →
  пройти модалку «Enable Trading» (Deploy Wallet → Enable Trading-подпись →
  Approve Tokens, 3 разовые подписи своим кошельком); (3) скопировать
  key/secret/passphrase + Address (Builders-страница) — вставить в бота;
  (4) рекомендовать включить Settings → Trading → **Auto-redeem wins**
  (одноразовый тумблер, дальше выигрыши редимятся автоматически без бота).
  Бот принимает: **apiKey / secret / passphrase** (точные имена полей
  подтверждены живой модалкой «View API Details», 2026-07-08) + **адрес
  deposit-кошелька** (из S2 — ВСЁ ЕЩЁ ОТКРЫТО, см. ниже). Валидация: тестовый
  L2-запрос (`GET /balance-allowance`, API_DETAILS §6). Сообщение-ликбез:
  приватный ключ юзера НИКОГДА не вводится в бота — только то, что получено
  после модалки (PAID_PHASE §Key model).
  **Два подтверждённых UX-требования (модалка View API Details):**
  (1) secret/passphrase показываются ОДИН раз («you won't be able to see them
  again») → в инструкции явно «скопируй все 3 сразу»; потерял → Create New.
  (2) Polymarket может отключить ключ при утечке (у ключа есть `Status`) →
  бот должен ловить auth-отказ, снимать ордера юзера, ставить на паузу и
  уведомлять (см. E4/риск-менеджер), а не спамить ошибками.
- [ ] **B3. PostgreSQL.** Отдельный контейнер в compose (PLAN §5: SQLite →
  Postgres для Фазы 2). Таблицы: users-creds, orders, fills, positions,
  quoter_log. SQLite детектора не трогаем (или мигрируем позже отдельно).
- [ ] **B4. Каркас quoter-процесса.** Отдельный сервис в docker-compose
  (PLAN §4G: «api + bot + scanner + quoter + postgres»), свой healthcheck по
  тому же паттерну heartbeat-файла, что у Фазы 1 (DEPLOY.md §5).

## Stage C — Paper-trading Quoter (~1.5–2.5 недели; ноль капитала)

FEASIBILITY §Путь п.1: вся логика против живого стакана БЕЗ реальных ордеров.

- [ ] **C1. WS Market-channel клиент.** URL/subscribe из API_DETAILS §1:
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
- [ ] **C4. Paper-исполнение.** Логировать would-be ордера в quoter_log;
  симулировать скоринг по формуле §4; сверять с живым `GET /order-scoring`
  логикой (критерии: live + min_size + в спреде + прожил oas).
- [ ] **C5. Метрика выхода.** Неделя paper-прогона: сколько бы заскорили,
  какой est-payout vs детекторский прогноз. Гейт на Stage D.

## Stage D — Live minimal: один рынок, копейки (~1–1.5 недели)

FEASIBILITY §Путь п.2: цель — проверить механику на реальных деньгах, НЕ заработать.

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
- [ ] **D8. Прогон 24ч на 1 рынке** (daily Up/Down, Reward=1, min_size), замер:
  rewards получено vs потери на fills vs комиссии. Гейт на Stage E/масштаб.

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
- НЕ cancel-and-replace на каждый тик мидпойнта (сброс oas/b; §oas).

## Definition of Done по фазе

Фаза 2 «стабильна» (гейт для биллинга и Фазы 3), когда: ≥2 недели живого фарма
на 1–3 рынках без ручных вмешательств; net (rewards − fills − fees) измерен и
положителен или осознанно принят; kill-switch и рестарты движка отработали в
бою; дашборды показывают цифры, сходящиеся с polymarket.com.
