# KadroPipeline

Полностью автономное кроссплатформенное приложение (**macOS / Windows / Linux**) с простым Web GUI для автоматического:
1. **Скачивания фильмов и сериалов (видео + звук)** по встроенным или добавленным CSV-спискам на **Диск 1** (`{Номер_ПУ}.{ext}` / `{Номер_ПУ}_s01e01.{ext}`).
2. **Перекодирования** на **Диск 2** (`{id}.mp4`: `480p`, `8 fps`, `H.264 yuv420p SDR`, звук `AAC 48 kHz Mono`, автоматический `HDR → SDR`).
3. **Нарезки стиллов** на **Диск 3** (Lossless `WebP` + ICC `sRGB`, `contact-sheet-*.jpg`, `catalog.json`, `editorial.csv`, `job.json`).
4. **Немедленной очистки исходника** с Диска 1 сразу после успешной записи Дисков 2 и 3.

## Установка и запуск в 1 клик
Всё необходимое (`Python`, `.venv`, зависимости, `FFmpeg`, `FFprobe`, `aria2c` / встроенный `libtorrent`) скачивается и настраивается автоматически:
* **Windows:** двойной клик по **`Install_Windows.bat`** (последующие запуски: `Start_Windows.bat`).
* **macOS:** двойной клик по **`Install_Mac.command`** (последующие запуски: `Start_Mac.command`).
* **Linux:** **`./install_linux.sh`** (последующие запуски: `./start_linux.sh`).

### Docker Compose (Windows / macOS / Linux)
Полностью изолированный контейнер со встроенными `Python 3.11`, `FFmpeg`, `aria2c`, `libtorrent` и `yt-dlp`:
* Скопируйте `.env.example` → `.env` и (при необходимости) укажите пути к 3 дискам (`E:/d1`, `/Volumes/Disk1` или `/mnt/disk1`).
* **Windows:** **`Start_Docker_Windows.bat`** (или `docker compose up -d --build`).
* **macOS / Linux:** **`./start_docker_mac_linux.sh`** (или `docker compose up -d --build`).

После запуска откроется Web GUI: `http://127.0.0.1:8780`.

Встроенные стартовые CSV находятся в папке `presets/csv/`, а ваши собственные списки сохраняются в `data/csv_library/`.

Подробное руководство оператора и работа с ветками GitHub (раскатка / откат) — в **[ИНСТРУКЦИЯ.md](ИНСТРУКЦИЯ.md)**.
