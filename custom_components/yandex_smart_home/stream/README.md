# Видеопотоки для Яндекса (WIP)

Заметки для разработки: зачем нужен пакет `stream/`, как он устроен, какие решения приняты и что осталось сделать.

## Зачем

Раньше `capability_video.py` отдавал Яндексу общий поток камеры (`camera.async_create_stream()`) через стандартные HLS-вьюхи HA. Этого оказалось мало:

1. **Абсолютное время в `tfdt`.** Плеер Яндекса ждёт, что в `tfdt` (baseMediaDecodeTime) у fMP4-фрагментов стоит абсолютное время. Муксер HA отсчитывает время от нуля. Нужен `output_ts_offset` = время старта потока, а это опция контейнера внутри `StreamMuxer.make_new_av`.
2. **Звук отдельной дорожкой.** Плеер Яндекса на iOS не играет звук, смешанный с видео. Поэтому звук отдаётся отдельной аудиодорожкой HLS (`#EXT-X-MEDIA:TYPE=AUDIO`).
3. **Быстрый первый плейлист.** LL-HLS Яндекс не поддерживает. Без LL-HLS стандартные вьюхи HA отдают master и плейлист только после двух готовых сегментов: при сегменте в 2 с это ~4.4 с вместо ~2.4 с.
4. **Не мешать HA.** Всё это не должно влиять на HA: ни на его фронтенд, ни на рекордер, ни на другие потоки.

## Как устроено

Для каждой камеры создаётся **отдельный** `YandexStream`, не связанный с `camera.stream`. У него свои настройки, свой воркер и свой муксер. HA не патчится: используются только наследование и штатная регистрация провайдера выхода через `PROVIDERS.register`.

| Файл          | Что внутри                                                                                                                | `av` |
| ------------- | ------------------------------------------------------------------------------------------------------------------------- | ---- |
| `__init__.py` | описание пакета, реэкспорт `HLS_AUDIO_PROVIDER`, `YandexStream`, `async_get_stream`, `async_register_views`               | нет  |
| `const.py`    | константы: имя провайдера аудио, длительность сегмента (2 с), `CONTAINER_OPTIONS`, ключ `hass.data`                      | нет  |
| `stream.py`   | `STREAM_SETTINGS` (сегмент 2 с, без LL-HLS); `YandexStream(Stream)`: свой `endpoint_url` и `_run_worker` (копия из HA); `async_get_stream()` создаёт и кэширует поток | нет  |
| `hls.py`      | HTTP-вьюхи: master, плейлист, init, сегменты, аудио; `HlsAudioStreamOutput` (провайдер `yandex_hls_audio`)                | нет  |
| `worker.py`   | `stream_worker` — копия из HA, создаёт `YandexStreamMuxer` и пишет тайминги в лог                                         | да   |
| `muxer.py`    | `YandexStreamMuxer(StreamMuxer)` пишет только видео, `AudioSegmentMuxer` — только аудио (`AudioSegment`), общий `open_segment_container()` | да   |

Модули `worker.py` и `muxer.py` подгружаются лениво из `YandexStream._run_worker`, уже в потоке воркера (так же делает HA). Поэтому при загрузке интеграции `av` не импортируется: `stream` не входит в `dependencies` манифеста.

### Поток данных
- `capability_video.py` → `async_get_stream()`. Поток для камеры берётся из кэша `YandexSmartHome.streams`, если там его нет — создаётся. Поток добавляется в `hass.data["stream"]["streams"]`, как это делает `create_stream`.
- Дальше `add_provider("hls")` и `add_provider("yandex_hls_audio")`, затем `start()` и `endpoint_url("hls")`. `endpoint_url` нужен обязательно: он создаёт `access_token`, без которого не работают ни `CloudStreamManager`, ни вьюхи.
- Воркер → `YandexStreamMuxer`. Видео режется на сегменты по ключевым кадрам, начиная с `SEGMENT_DURATION`. Аудиопакеты уходят в `AudioSegmentMuxer`.
- На границе сегмента **сначала** закрывается аудиосегмент, потом видеосегмент с тем же номером. Поэтому, когда master видит готовый видеосегмент, уже известно, есть ли у него звук. Ждать с таймаутом не нужно.
- У видео и аудио одинаковый `output_ts_offset` (время старта потока), поэтому `tfdt` абсолютный в обоих и дорожки синхронизируются по времени.

### Вьюхи и URL

Пути относительные от master, поэтому одинаковы для прямого режима и облака.

| Путь                      | view (облако)     | Что отдаёт                                                                                                           |
| ------------------------- | ----------------- | -------------------------------------------------------------------------------------------------------------------- |
| `master_playlist.m3u8`    | `master_playlist` | после первого готового сегмента; `#EXT-X-MEDIA` и `mp4a` в `CODECS` — только если у этого сегмента есть аудиосегмент |
| `playlist.m3u8`           | `playlist`        | плейлист видео после первого готового сегмента                                                                       |
| `init.mp4`                | `init`            | init видео                                                                                                           |
| `segment/{seq}.m4s`       | `segment`         | сегмент видео                                                                                                        |
| `audio/playlist.m3u8`     | `audio/playlist`  | плейлист аудио                                                                                                       |
| `audio/init.mp4`          | `audio/init`      | init аудио (`audio/mp4`)                                                                                             |
| `audio/segment/{seq}.m4s` | `audio/segment`   | сегмент аудио                                                                                                        |

- Прямой режим: `/api/yandex_smart_home/hls/{token}/…`. Вьюхи регистрируются при первом запросе потока (`capability_video` → `async_register_views`).
- Облако: `https://stream.yaha-cloud.ru/{id}/…`. Облако присылает view и `sequence`, `CloudStreamManager` направляет запрос во вьюху. Пересылку аудио-view нужно поддержать в облачном пересыльщике.
- Все вьюхи обслуживают только `YandexStream`, для остальных потоков отвечают 404.
- Вьюхи частей и блокирующие LL-HLS-запросы (`_HLS_msn`/`_HLS_part`) не поддерживаются.

Пакет завязан на внутренности HA stream, поэтому его загрузка ограничена запросом потока: `capability_video` и `cloud_stream` импортируют его внутри функций, а вьюхи регистрируются при первом запросе потока (`capability_video` → `async_register_views`). Если HA изменится несовместимо, упадёт только запрос потока с камеры, а не вся интеграция. Импортировать пакет на уровне модулей интеграции нельзя (кроме `TYPE_CHECKING`).

## Код, скопированный из HA (сверять при обновлении HA)

Скопировано из HA **2026.9**:
- `stream_worker` → `stream/worker.py`. Отличия: `YandexStreamMuxer` вместо `StreamMuxer` и debug-логи таймингов. Вырезано: keyframe converter (нужен только для снимков из `camera.stream`), запись диагностики (показывается только для `camera.stream`), подмена настроек на `STREAM_SETTINGS_NON_LL_HLS` для HLS-источников (LL-HLS у нас и так выключен).
- `Stream._run_worker` → `YandexStream._run_worker`. Отличие: вызывается наш `stream_worker`, нет записи диагностики.
- Тело `StreamMuxer.make_new_av` → `YandexStreamMuxer.make_new_av` и `open_segment_container()`. Опции контейнера взяты из режима без LL-HLS.

Используются приватные API HA:
- `ha_stream._convert_stream_options`, `ha_stream._should_retry`;
- атрибуты `Stream`: `_thread_quit`, `_diagnostics` (только чтобы создать `StreamState`), `_fast_restart_once`, `_logger`, `_set_state`;
- атрибуты `StreamMuxer`: `_stream_settings`, `_start_time`, `_segment_start_dts`, `_add_stream_from_template`.

## Принятые решения и отброшенные варианты

- **Monkey-patch `worker.StreamMuxer`** (фабрика через `setattr`) — отброшен: глобальное состояние, некрасиво. Вместо него наследование и копия `stream_worker`/`_run_worker`.
- **Свой поток или общий `camera.stream`** — выбран свой: иначе пришлось бы менять поведение фронтенда и рекордера HA. Цена — второе RTSP-подключение к камере, пока смотрит Яндекс. Поток сам останавливается через `OUTPUT_IDLE_TIMEOUT` (30 с) без запросов.
- **Из `hass.data["stream"]["streams"]` потоки не удаляются**, как и в HA. Через этот список вьюхи находят поток по токену, а HA при выключении останавливает воркеры. Кэш `YandexSmartHome.streams` живёт, пока работает HA, поэтому на камеру всегда не больше одного потока.
- **Уменьшение `analyzeduration`/`probesize`** — пробовали и убрали, поток открывается со стандартными параметрами ffmpeg.
- **LL-HLS** выключен и не поддерживается: `ll_hls=False`, нет вьюх частей.
- **Состояние камеры.** Наш поток не связан с сущностью камеры: при его падении камера не становится `unavailable`, и нет `async_write_ha_state` по событиям потока. У Generic/ONVIF состояние `streaming` от потока HA и раньше не зависело.

## Замеры

Камера с GOP 2 с, облачный режим, до своих вьюх:
- `Segment 0 (2.000s) is ready at 2.378s`
- `Segment 1 (2.000s) is ready at 4.379s`
- `master_playlist … handled in 3.387s, at 4.392s` — master ждал второй сегмент.

Со своими вьюхами master отдаётся сразу после сегмента 0 (~2.4 с). Пользователь проверил: «вроде работает неплохо».

## Отладка

```yaml
logger:
  logs:
    custom_components.yandex_smart_home: debug
```

- `stream.worker`: `Stream opened in …`, `Audio bitstream filter detected at …`, `First keyframe received at …`.
- `stream.muxer`: `Segment N (…) is ready at …` для первых трёх сегментов, `Container options: …`, `Audio segment N has no packets, skipping`.
- `cloud_stream`: по строке на запрос из облака (view, `seq`, query, статус, размер, `handled in`, `sent in`, время от `async_start`).

## Что осталось / известные проблемы

- [ ] Тесты не написаны. `tests/test_capability_video.py::test_capability_video_stream_request_stream` падает: тест подменяет `async_create_stream`, а в `hass.data` нет данных интеграции. mypy и ruff не запускались.
- [ ] Звук отдельной дорожкой проверен только на синтетическом файле (h264 + AAC и h264 без звука), на реальной камере и плеере Яндекса под iOS — нет. Быстрый master проверен на реальной камере до появления отдельной аудиодорожки.
- [ ] Облачный пересыльщик должен поддержать `audio/playlist.m3u8`, `audio/init.mp4` и `audio/segment/{seq}.m4s` (view `audio/playlist`, `audio/init`, `audio/segment`).
- [ ] `CloudStreamManager` обрабатывает запросы облака по одному (`await` в цикле `async for`). Пока плейлист ждёт сегмент, остальные запросы стоят в очереди. Если в логах `handled in` выстроится лесенкой — перейти на `create_task` для каждого сообщения.
- [ ] `YandexSmartHome.async_unload_entry` останавливает все потоки из кэша, а не только потоки этой config entry.
- [ ] Если звук у камеры появляется не с первого сегмента, master, отданный раньше, его не укажет.
- [ ] Если у камеры нет звука, провайдер `yandex_hls_audio` висит до тайм-аута старта (60 с) и потом удаляется. Это безвредно.
- [ ] `get_dynamic_camera_stream_settings` берётся только для `orientation`, а предзагрузка у нашего потока всегда выключена.
- [ ] Время до первого плейлиста по-прежнему ограничено GOP камеры: сегмент режется только по ключевому кадру, перекодирования нет. Для ускорения можно советовать пользователям ставить I-frame interval 1–2 с.
