<p align="center">
  <img src="docs/assets/warpbuster-logo.png" alt="WarpBuster logo" width="240">
</p>

# WarpBuster

WarpBuster восстанавливает повреждённый или пропавший GPS в FIT-файлах тренировок. На вход подаётся FIT и, по возможности, GPX фактически пройденного маршрута. Результат — исправленный FIT и отчёт с картой, причинами решений и списком изменённых полей (FIT diff).

[Веб-сервис](https://warpbuster.ru/fix) · [CLI](#cli) · [Repair API](#api)

## Как работает восстановление

1. **Детекция по исходному FIT.** Алгоритм анализирует время, расстояние и физическую достижимость соседних GPS-точек. Он ищет скачки, ложные участки и пропуски. Сам по себе невозможный переход не указывает, какую точку менять. GPX участвует только в реконструкции, поэтому правдоподобный крюк, разворот или отклонение от маршрута сохраняются.
2. **Локальный ремонт по GPX.** Сохранившийся GPS до или после пропуска помогает привязать его к нужному участку трассы и определить направление. Кандидат проверяется по времени, паузам и физическим ограничениям. Если пригодны только некоторые участки, WarpBuster записывает частичный результат и объясняет причины отказов в отчёте.
3. **Полная потеря GPS.** При отсутствии пригодных координат WarpBuster может восстановить запись по одному непрерывному GPX от старта до финиша. Оставшиеся точки проверяются на физическую достижимость от предполагаемых границ маршрута. Достижимые наблюдения и устойчивые фрагменты GPS защищают запись от полной замены. Прогресс по маршруту оценивается по накопленной дистанции FIT, записанной скорости или активному времени. Итоговая дистанция берётся из GPX, а расхождение с FIT показывается в отчёте.
4. **OpenStreetMap для оставшихся разрывов.** Когда GPX не дал подходящего решения, WarpBuster может построить варианты между надёжными опорными точками и проверить их на правдоподобие. Выбранный путь по OSM помечается как приблизительный. Данные высот (DEM) могут помочь сравнить варианты и заполнить отсутствующую высоту в подходящих OSM-разрывах. Без GPX по умолчанию нужно не менее 51% пригодного GPS по активному времени.

При записи WarpBuster сохраняет исходный FIT, временные метки, события таймера и независимую телеметрию, включая пульс, каденс, мощность и имеющуюся высоту. Меняются координаты и зависимые поля в пределах выбранного ремонта. Выходной FIT проходит валидацию.

[Модель детекции](docs/DETECTION_MODEL.md) · [Подробный алгоритм и ветви решений](docs/ALGORITHM.md)

## Web

Откройте [warpbuster.ru/fix](https://warpbuster.ru/fix), загрузите FIT или ZIP с одним FIT и добавьте GPX, если он есть. В результате можно сравнить исходный трек, восстановленный трек и GPX, посмотреть темп по километрам и скачать исправленный FIT.

Карта и сводка доступны по ссылке на результат. Для скачивания FIT нужна сессия браузера, из которого сделана загрузка. На публичном сервере файлы хранятся 7 дней. [Локальный запуск и настройки Web](web/README.md)

## CLI

Нужен Python 3.14 или новее. Из корня клонированного репозитория:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

```bash
warpbuster analyze activity.fit --html
warpbuster process activity.fit route.gpx --osm-mode disabled --dry-run --json
warpbuster process activity.fit route.gpx --osm-mode disabled --html
warpbuster validate activity.fixed.fit
warpbuster diff activity.fit activity.fixed.fit
```

`process` записывает `activity.fixed.fit`, если есть применимые изменения. `--html` добавляет интерактивный отчёт, `--json` выводит машиночитаемые данные, а `--dry-run` строит план. Можно передать только FIT. Для OSM установите `python -m pip install ./packages/osm-manager ./packages/osm-routing` и выберите `--osm-mode auto` для загрузки покрытия или `offline` для работы с кешем.

[Все команды и параметры CLI](docs/CLI_SPEC.md)

## API

Асинхронный Repair API использует ту же обработку, что и Web. Создайте анонимную сессию, отправьте FIT или ZIP в поле `activity` и необязательный GPX в поле `course`. Сохраните токен и ссылки из ответа. Пример требует `curl` и `jq`.

```bash
api=https://warpbuster.ru/api/repair/v1
token=$(curl -fsS -X POST "$api/sessions" | jq -er '.access_token')
job=$(curl -fsS "$api/jobs" -H "Authorization: Bearer $token" \
  -F 'activity=@activity.fit' -F 'course=@route.gpx')

curl -fsSi "$(jq -er '.status_url' <<< "$job")" -H "Authorization: Bearer $token"
```

Опрашивайте `status_url` с интервалом из `Retry-After`. При `ready` скачайте JSON-отчёт. Исправленный FIT доступен при `can_download: true`.

```bash
curl -fsS "$(jq -er '.report_url' <<< "$job")" -o repair.json
curl -fsS "$(jq -er '.fit_url' <<< "$job")" -H "Authorization: Bearer $token" \
  -o activity.fixed.fit
```

`web_url` открывает результат в браузере. Статус и JSON доступны по ссылке, для скачивания FIT нужен токен загрузившей сессии. [Интерактивная документация](https://warpbuster.ru/api/docs) · [OpenAPI](https://warpbuster.ru/api/repair/v1/openapi.json) · [Контракт и ошибки](web/README.md#публичный-api-восстановления-fit)

## Дополнительно

- [Архитектура Core](docs/ARCHITECTURE.md) и [планы развития](ROADMAP.MD).
- [Python API](src/warpbuster/pipeline/repair.py), [анализ Trail Companion CSV](docs/CLI_SPEC.md#21-warpbuster-analyze-gps) и пакетная обработка через `python scripts/repair_pairs.py --help`.
- [Стратегия тестирования](docs/TEST_STRATEGY.md) и [запуск тестов](scripts/test-all.sh).
