# ScreenPeek (v0.1 MVP — Phase 1)

Сверхлёгкий кроссплатформенный (**macOS + Windows**) плавающий мини-экран («видеоглазок») для просмотра экрана второго компьютера по локальной сети (LAN).

> **Статус проекта:** строго **Phase 1 (v0.1 MVP)** — только локальная сеть и только просмотр (без управления мышью/клавиатурой, звука, WAN/STUN/TURN и сборщиков установщиков). Архитектура модульная и готова к расширению в следующих фазах (`input/`, смена кодека/транспорта).

---

## Возможности MVP

- **On-Demand стриминг**: захват экрана запускается **только** пока подключён активный viewer. После закрытия/скрытия окна поток мгновенно останавливается (`0%` трафика и CPU в простое, на macOS сразу гаснет индикатор записи экрана).
- **Пропуск статичных кадров**: быстрая сигнатура (`128×72` сэмпл + `blake2b`) — если экран не изменился, JPEG не пережимается и не отправляется; раз в секунду уходит компактный keepalive.
- **Backpressure (drop-oldest)**: однослотовый буфер (`LatestFrameSlot`) на стороне сервера и loopback-моста. Медленный клиент не копит очередь — старый кадр отбрасывается, приходит только самый свежий.
- **Шифрование и авторизация**: ключи выводятся через **HKDF-SHA256** из общего секрета (`config.json`): `Authorization: Bearer` для `/info` и `/stream` + **AES-256-GCM** (с привязкой 24-байтного заголовка кадра как AAD). Общий секрет не передаётся в JS WebView.
- **Автопоиск в LAN**: mDNS (`_screenpeek._tcp.local.`) через `zeroconf` с отображением необратимого fingerprint ключа (`✓ Match` / `mismatch`).
- **Нативный захват экрана (BGRA без лишнего копирования)**:
  - **Windows**: `dxcam` (DXGI Desktop Duplication с `output_color="BGRA"` — **OpenCV / `cv2` не требуется**) с автоматическим fallback на `mss`.
  - **macOS**: нативный **ScreenCaptureKit** (`SCShareableContent` + `SCStream` через PyObjC) — без `osascript` и без устаревшего `CGWindowListCreateImage`.
- **Быстрый JPEG**: `simplejpeg` (`colorspace="BGRA"` напрямую, `4:4:4` при качестве ≥ 82 для чёткого текста в коде) с автоматическим fallback на Pillow JPEG (`BGRX`).
- **Точный frame-pacing 60 FPS**: на Windows захват поднимает разрешение системного таймера (`timeBeginPeriod(1)` только во время активного стрима) и использует deadline-планировщик вместо `Event.wait`, исключая квантование сна до 15–31 мс.
- **Безрамочный плавающий viewer**: `pywebview` поверх всех окон (`on_top=True`), закруглённые углы, отрисовка через `createImageBitmap` → `<canvas>` с сохранением пропорций, DPR и drop-oldest, автоскрываемый HUD при наведении + **закрепляемая плашка статистики в углу** (`FPS | ms | ENC ms | backend`, кнопка-булавка сохраняет состояние `hud_pinned` в `config.json`). При fallback на `mss` бейдж бэкенда подсвечивается жёлтым.
- **Трей / статус-бар**: `pystray` в трее Windows и в меню-баре macOS с `NSApplicationActivationPolicyAccessory` (приложение **не появляется в Dock**). На macOS `pystray` работает в главном процессе, а `pywebview` — в изолированном дочернем процессе (`spawn`), чтобы избежать конфликтов главного потока Cocoa.
- **Глобальный хоткей**: по умолчанию `Ctrl+Alt+P` (Windows) / `Cmd+Option+P` (macOS) мгновенно показывает/скрывает окно (и закрывает поток при скрытии). `Esc` при фокусе на окне также скрывает viewer.

---

## Установка

Требуется Python 3.10+.

```bash
python -m venv .venv
```

**Windows (PowerShell):**
```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS:**
```bash
source .venv/bin/activate
pip install -r requirements.txt
```

> На Windows для `pywebview` используется системный WebView2 Runtime (обычно уже установлен в Windows 10/11).

---

## Быстрый старт и локальная проверка (`--self-view`)

Проверить захват, кодирование JPEG, шифрование AES-256-GCM, FPS, RTT-пинг и время кодирования можно **на одном ПК** без второго компьютера:

```bash
python -m screenpeek --self-view
```

Откроется плавающее окно, подключённое к локальному серверу по loopback (`127.0.0.1`). Наведите курсор на окно, чтобы увидеть HUD с метриками (`fps`, `ms`, `enc`, разрешение, бэкенды). Нажмите `Esc` или `Ctrl+Alt+P` / `Cmd+Option+P`, чтобы скрыть окно и мгновенно остановить захват.

### Просмотр второго компьютера по LAN

1. Запустите `python -m screenpeek` на обоих компьютерах (один раз создастся `config.json`).
2. Откройте **Settings** (иконка в трее → `Settings…` или шестерёнка в HUD).
3. Скопируйте **Shared secret** с первого ПК и вставьте на второй ПК → **Save & Apply**.
4. Убедитесь, что совпадает **fingerprint** (`KEY XXXXXXXX`), и нажмите на найденный ПК в списке **LAN Peers** (или введите `IP:47821` вручную).

Путь к `config.json` по умолчанию:
- **Windows:** `%APPDATA%\ScreenPeek\config.json`
- **macOS:** `~/Library/Application Support/ScreenPeek/config.json`
- **Linux:** `~/.config/screenpeek/config.json`

### Полезные флаги CLI

```bash
python -m screenpeek --self-view --fps 60 --quality 80 --scale 1.0
python -m screenpeek --self-view --debug-perf   # логи grab/sig/enc/encrypt_send/decrypt/ping раз в секунду
python -m screenpeek --target 192.168.1.42:47821
python -m screenpeek --server-only --port 47821
python -m screenpeek --viewer-only --target 192.168.1.42:47821
python -m screenpeek --config ./my-config.json --debug
```

Советы по настройке:
- **Target FPS**: `Save & Apply` обновляет лимит на лету без перезапуска сервера.
- **JPEG Quality**: `>= 82` включает цветовую субдискретизацию **4:4:4** для максимально чёткого мелкого текста в коде (немного выше нагрузка на энкодер и трафик).
- **Frame Scale**: для маленького окна просмотра на 2K/4K мониторе оптимально `0.5–0.75`.

---

## Выдача разрешения «Запись экрана» (Screen Recording) на macOS

ScreenPeek использует нативный Apple **ScreenCaptureKit** (`macOS 12.3+`). Без разрешения macOS вернёт ошибку `permission_denied` и не отдаст кадры экрана.

1. Откройте **Системные настройки (System Settings)** → **Конфиденциальность и безопасность (Privacy & Security)** → **Запись экрана и системного аудио (Screen Recording)**.
   *(Или нажмите кнопку **Open Screen Recording Settings** прямо в окне ошибки ScreenPeek.)*
2. Включите переключатель для приложения, из которого запущен ScreenPeek:
   - при запуске из терминала — **Terminal** (или **iTerm2** / **VS Code** / **Cursor**);
   - при запуске через отдельный Python/app-бандл — соответствующий **Python** / **ScreenPeek**.
3. Полностью перезапустите приложение/терминал (`Cmd+Q` и снова откройте), чтобы macOS применила новое разрешение TCC.
4. Для работы **глобального хоткея** (`Cmd+Option+P`) на macOS также может понадобиться разрешение в **Конфиденциальность и безопасность → Универсальный доступ (Accessibility)**. Если оно не выдано, viewer всё равно открывается/закрывается из меню-бара и по `Esc`.
5. Для автопоиска по mDNS при первом запуске подтвердите системный запрос **Локальная сеть (Local Network)** (macOS 15+).

### Брандмауэр (Windows / macOS)

Убедитесь, что в локальной сети разрешён входящий TCP-трафик на порт `47821` (по умолчанию) и UDP `5353` для mDNS (`_screenpeek._tcp.local.`).

---

## Структура проекта

```text
screenpeek/
  __init__.py      # метаданные версии и протокола
  __main__.py      # CLI (--self-view, --target, --server-only, ...)
  app.py           # оркестрация: сервер, mDNS, хоткей, трей, жизненный цикл окон
  config.py        # config.json, валидация, нормализация хоткеев
  discovery.py     # mDNS через zeroconf (_screenpeek._tcp.local.)
  crypto.py        # HKDF-SHA256, Bearer-авторизация, AES-256-GCM с AAD
  codec.py         # FrameEncoder + JpegEncoder (simplejpeg → Pillow) + static hash
  capture/
    __init__.py    # фабрика create_capturer()
    base.py        # ABC ScreenCapturer, MonitorInfo, CapturedFrame
    windows.py     # dxcam (с fallback на mss)
    macos.py       # нативный ScreenCaptureKit (SCStream, без osascript/CGWindowListCreateImage)
  protocol.py      # 24-байтный бинарный заголовок + JSON control (резерв под input/)
  server.py        # aiohttp WebSocket /stream и REST /info (on-demand + backpressure)
  viewer.py        # StreamClient + loopback UI bridge + pywebview (Windows / macOS spawn proxy)
  tray.py          # pystray + NSApplicationActivationPolicyAccessory на macOS
  ui/              # viewer.html/css/js и settings.html/css/js
tests/
  test_config.py
  test_crypto.py
  test_protocol.py
  test_streaming.py
```

---

## Локальная сборка (`.app` / `.dmg` на macOS и `.exe` на Windows)

Без ожидания GitHub Actions — одной командой из корня проекта:

```bash
python build.py
```

- **На macOS:** собирает `dist/ScreenPeek.app` через `ScreenPeek.spec` (с `LSUIElement=True`, `CFBundleIdentifier=com.6k1ttles.screenpeek`, `NSScreenCaptureUsageDescription`) и автоматически упаковывает его в `dist/ScreenPeek.dmg` через `hdiutil create` (флаг `--skip-dmg` отключает создание `.dmg`).
- **На Windows:** собирает автономный `dist/ScreenPeek.exe` (`--onefile`, без консоли).

---

## Юнит-тесты

Запуск через встроенный `unittest`:

```bash
python -m unittest discover -s tests -v
```
