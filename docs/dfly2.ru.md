[English](dfly2.md) | **Русский** · [Инструкция Spark Link](../desktop/README.ru.md)

# DFly2 на трёх DGX Spark

Spark Link добавляет нативный режим `draft-dfly2` в управляемую CUDA/RPC-сборку llama.cpp для двух вариантов целевых GGUF. Итоговые профили проверены с Unsloth `2026.11.12`, Unsloth Zoo `2026.11.13` и llama.cpp `b12827-mix-034de92`, коммит `27ded53d092fdcefcae41209805c6c3ff285b058`. Сборщик сверяет полный хеш коммита, а патч для Studio `2026.11.12` проверяет точные хеши файлов бэкенда. [Релиз Unsloth llama.cpp](https://github.com/unslothai/llama.cpp/releases/tag/b12827-mix-034de92)

| Целевой GGUF | Вариант | Исходный чекпойнт драфтера |
| --- | --- | --- |
| `orcarouter/GLM-5.3-Flash-Uncensored-GGUF` | `Q6_K` | [AngelSlim/GLM-5.3-Flash-DFly2-B6, ревизия `d714f8ede02e9a2952b6a39ec7daee2db5949a94`](https://huggingface.co/AngelSlim/GLM-5.3-Flash-DFly2-B6/tree/d714f8ede02e9a2952b6a39ec7daee2db5949a94) |
| `unsloth/DeepSeek-V4.1-Flash-1017-GGUF` | `UD-Q2_K_XL` | [AngelSlim/DS-V4.1-Flash-DFly2-B6, ревизия `d08e55a6897b1974307ea9771038838de5986e66`](https://huggingface.co/AngelSlim/DS-V4.1-Flash-DFly2-B6/tree/d08e55a6897b1974307ea9771038838de5986e66) |

DFly2 предлагает блок токенов, используя сохранённые строки внимания и выборки разреженного индексатора целевой модели. Отдельный KV-кеш драфтера занимает ноль байт. В памяти остаются его веса и рабочие буферы ограниченного размера, а целевой модели нужны буферы проверки и отката. Сэмплер целевой модели проверяет предложения и сохраняет её распределение сэмплирования. Доля принятых токенов и скорость зависят от нагрузки. Свойство сэмплирования само по себе не устанавливает качество на всех бенчмарках. [Статья DFly2](https://arxiv.org/abs/2611.34776) · [Патч движка](../dual_spark/patches/dfly2-b12827.patch)

В проверенном компактном драфтере GLM квантование `Q4_K` применяется к девяти тензорам маршрутизируемых экспертов вспомогательной модели. Остальные тензоры драфтера побайтово совпадают с исходными. Целевая GLM использует исходные веса `Q6_K` и KV-кеш F16. Профиль DeepSeek использует исходные веса `UD-Q2_K_XL` и KV-кеш F16.

## Установка и обновление

На головном узле используйте сборку Spark Link, в которую включены патчи и вспомогательные программы DFly2. Для нового кластера следуйте стандартной инструкции приложения. Для существующего выгрузите модель в Studio и выберите **Обновления → Обновить Studio и RPC**. Spark Link запускает официальный установщик Unsloth, применяет патч Studio для поддерживаемой версии и согласует CUDA/RDMA-рантайм каждого настроенного рабочего узла. [Установка приложения](../desktop/README.ru.md) · [Код обновления](../desktop/spark_link/jobs.py)

Для отдельной двухузловой установки с CLI доступны команды `connect-dual-spark install`, `connect-dual-spark update-unsloth`, `connect-dual-spark status` и `connect-dual-spark check`. Трёхузловой топологией управляет приложение. [Инструкция CLI](../README.ru.md)

## Загрузка через Studio

Используйте локальный DFly2 GGUF, совместимый с выбранной целевой моделью. Опубликованные выше чекпойнты имеют формат Safetensors. Для конвертации запустите конвертер из выбранного пропатченного исходника llama.cpp и укажите первый шард целевого GGUF. Конвертер читает из него токенизатор и метаданные архитектуры. В переменных укажите локальный каталог исходников и пути к файлам.

```bash
LLAMA_CPP_DIR="$HOME/.local/share/connect-dual-spark/fastload/current/source"
STUDIO_PYTHON="$HOME/.unsloth/studio/unsloth_studio/bin/python"
"$STUDIO_PYTHON" "$LLAMA_CPP_DIR/convert_hf_to_gguf.py" "$DRAFT_CHECKPOINT_DIR" \
  --target-model-dir "$TARGET_GGUF_FIRST_SHARD" \
  --outtype bf16 --outfile "$DRAFT_GGUF"
```

Только для **GLM**: результат конвертации BF16 занимает около 19,3 GiB и отличается от компактного драфтера, использованного при проверке контекста 1M. Чтобы воспроизвести компактный вариант, задайте `GLM_DRAFT_Q4` как путь к новому файлу и выполните команды ниже. Они собирают CPU-версию `llama-quantize` в отдельном каталоге и создают для каждого неэкспертного тензора правило с экранированным и привязанным к границам имени регулярным выражением. Девять тензоров маршрутизируемых экспертов получают тип `Q4_K`, остальные 85 сохраняют исходный тип. `STUDIO_PYTHON` использует установленное окружение Studio с зависимостями `gguf-py`, включая NumPy, tqdm, PyYAML и requests; `PYTHONPATH` указывает на `gguf-py` из тех же пропатченных исходников.

```bash
(
  set -eu
  : "${LLAMA_CPP_DIR:?}" "${STUDIO_PYTHON:?}" "${DRAFT_GGUF:?}" "${GLM_DRAFT_Q4:?}"
  QUANT_BUILD_DIR="${QUANT_BUILD_DIR:-$PWD/dfly2-quant-build}"
  NONEXPERT_TYPES_FILE="${GLM_DRAFT_Q4}.nonexpert-types.txt"
  test ! -e "$GLM_DRAFT_Q4"
  test ! -e "$GLM_DRAFT_Q4.partial"
  cmake -S "$LLAMA_CPP_DIR" -B "$QUANT_BUILD_DIR" \
    -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=OFF -DGGML_METAL=OFF
  cmake --build "$QUANT_BUILD_DIR" --target llama-quantize --parallel 12
  PYTHONPATH="$LLAMA_CPP_DIR/gguf-py${PYTHONPATH:+:$PYTHONPATH}" \
    "$STUDIO_PYTHON" - "$DRAFT_GGUF" "$NONEXPERT_TYPES_FILE" <<'PY'
import re
import sys
from pathlib import Path
from gguf import GGUFReader

tensors = GGUFReader(sys.argv[1]).tensors
expert = re.compile(r'blk\.[0-2]\.ffn_(?:down|gate|up)_exps\.weight')
expected = {f'blk.{layer}.ffn_{part}_exps.weight'
            for layer in range(3) for part in ('down', 'gate', 'up')}
names = [tensor.name for tensor in tensors]
if len(names) != 94 or len(set(names)) != 94 or {name for name in names if expert.fullmatch(name)} != expected:
    raise SystemExit('Unexpected GLM drafter tensor names; refusing quantization')
if any(tensor.tensor_type.name not in ('F32', 'BF16') for tensor in tensors):
    raise SystemExit('Expected the original F32/BF16 converter output')
with Path(sys.argv[2]).open('x', encoding='utf-8') as output:
    for tensor in tensors:
        if not expert.fullmatch(tensor.name):
            output.write('^' + re.escape(tensor.name) + '$=' + tensor.tensor_type.name.lower() + '\n')
PY
  "$QUANT_BUILD_DIR/bin/llama-quantize" --pure \
    --tensor-type-file "$NONEXPERT_TYPES_FILE" \
    "$DRAFT_GGUF" "$GLM_DRAFT_Q4.partial" Q4_K_S 12
  mv "$GLM_DRAFT_Q4.partial" "$GLM_DRAFT_Q4"
  sha256sum "$GLM_DRAFT_Q4"
)
```

Размер сохранённого проверенного компактного драфтера GLM — **6 804 446 880 байт**, SHA-256 — `6ae08e1b4e1732587dc3d89c2c4aa576a715dcfc47130beaa36fb562b6198531`. Укажите `GLM_DRAFT_Q4` как путь к драфтеру в Studio; файл с другой контрольной суммой не идентичен проверенному артефакту. Для DeepSeek используется BF16-результат конвертера, этот рецепт GLM к нему не применяется.

В Studio выберите вариант целевой модели и задайте контекст `1048576`, четыре слота с общим KV-кешем `f16`, batch `4096` и ubatch `512`. Оставьте поддержку изображений и видео включённой. Разбиение целевой модели задайте в настройках её размещения Spark Link в порядке устройств `CUDA0`, `RPC0`, `RPC1`. Для драфтера укажите устройство отдельно в расширенных аргументах llama.cpp.

| Проверенная целевая модель | Разбиение слоёв | Устройство драфтера | Глубина |
| --- | --- | --- | ---: |
| GLM Q6_K | `33/31/36` | `RPC1` | 2 |
| DeepSeek UD-Q2_K_XL | `30/33/37` | `CUDA0` | 2 |

Для GLM укажите локальный файл компактного драфтера.

```text
--spec-type draft-dfly2 --spec-draft-model /path/to/glm-draft.gguf --spec-draft-n-max 2 --spec-draft-device RPC1 --spec-draft-ngl all --fit-target 2048
```

Для DeepSeek укажите локальный файл её драфтера и чтение таблицы Engram по мере обращения.

```text
--spec-type draft-dfly2 --spec-draft-model /path/to/deepseek-draft.gguf --spec-draft-n-max 2 --spec-draft-device CUDA0 --spec-draft-ngl all --fit-target 2048 --lazy-mode on
```

Оставьте в Studio режим спекулятивного декодирования **Auto** и пустое отдельное поле глубины, чтобы применялись нативные флаги DFly2. Откройте Run settings через шестерёнку именно у строки **On Device → модель → квант**, включите **Always load with these settings** и сохраните профиль. Список моделей читает браузерный пресет в дополнение к серверным настройкам API. Шестерёнка уже загруженной модели в API Monitor может относиться к пути снимка — это другой ключ пресета, чем ID репозитория. Явный режим, отличный от Auto, или значение в отдельном поле глубины имеет приоритет над унаследованными нативными флагами. [Патч Studio](../dual_spark/patches/studio-dfly2-2026.11.12.patch)

Те же флаги можно передать в `POST /api/inference/load` в массиве `llama_extra_args`, по одному токену на элемент. Для сохранённых настроек используйте `GET` и `PUT /api/settings/openai-auto-switch/overrides` с привязкой к модели и варианту из Studio. Схемы запросов доступны в `/openapi.json` установленной Studio. При наследовании сохранённого нативного профиля задайте `speculative_type` равным `auto` или опустите это поле, а `spec_draft_n_max` оставьте незаданным. Auto использует DFly2, когда в итоговых настройках присутствуют эти нативные флаги и совместимый локальный драфтер. [Код сохранённых настроек](../dual_spark/patches/studio-dfly2-2026.11.12.patch)

## Проверка установки и восстановление

На головном узле проверьте управляемую сборку для обеих пар. Выполните команду с установленным вспомогательным скриптом и путём к конфигурации каждой пары. У совместимой сборки поля `state` и `dfly2` имеют значения `current` и `active`.

```bash
python3 "$FASTLOAD_MANAGER" status --config "$PAIR_CONFIG"
```

После загрузки модели проверьте, что поле `spec_drafter_kind` в ответе Studio равно `dfly2`. Поле `speculative_type` отражает выбранный в интерфейсе режим и может быть пустым, когда нативный метод задан расширенными аргументами. Сверьте `--spec-type draft-dfly2` в фактической команде дочернего процесса, а в журнале llama-server — контекст, четыре слота, F16 KV целевой модели и три устройства. Запустите генерацию текста и проверьте положительные счётчики предложенных и принятых токенов. Проверьте рассуждения, инструменты, изображения и видео через интерфейс и API. При unified KV четыре слота делят общий бюджет контекста. Значение `1048576` подтверждает настроенный предел. Запрос полной длины требует отдельной проверки.

Fastload готовит новую сборку в отдельном каталоге и сверяет хеши исходников, патча и бинарных файлов перед переключением. Активная модель может отложить переключение. При сбое сборки или проверки рабочего узла сохраняется либо восстанавливается предыдущая версия. Приложение также сохраняет снимок рантайма Studio и базы данных для восстановления. Если коммит исходников меняется, Fastload показывает `unsupported-source` для DFly2 и поддерживает совместимую RPC-сборку для новых исходников. Если хеш файла Studio отличается от поддерживаемого или патч движка не применяется, обновление сообщает о расхождении исходников. Проверьте журнал и повторите управляемое обновление после восстановления поддерживаемого комплекта. [Согласование Studio](../dual_spark/studio_dfly2.py) · [Fastload](../dual_spark/fastload_manager.py)

Тесты жизненного цикла и сборщика можно запустить из репозитория без кластера Spark.

```bash
python3 -B -m unittest discover -s tests -p test_studio_dfly2_lifecycle.py
python3 -B -m unittest discover -s tests -p test_fastload_manager.py
PYTHONPATH=desktop python3 -B -m unittest discover -s desktop/tests -p test_update_recovery.py
```

[Нативный математический тест](../tests/native_dfly2/README.md) сравнивает оба графа драфтера с независимым эталоном NumPy до верификации основной моделью. [Регрессор RPC-кэша](../tests/native_rpc_cache/README.md) проверяет сброс после освобождения буфера, фактическое повторное использование графов и предел в 1024 записи на исходном CPU RPC-воркере. Оба теста принимают закреплённые исходники и собираются во временных каталогах.

[Регрессор Studio](../tests/studio_dfly2/README.md) сверяет точные исходники backend и проверяет сохранённые настройки, расчёт памяти и поток Responses. При обработке промпта GGUF маршрут `/v1/responses` отправляет `response.in_progress` только при продвижении нативного счётчика обработанных токенов. Это даёт SSE-клиентам события прогресса во время длинного prefill. Застывший или повторяющийся счётчик не продлевает ожидание.

## Производительность

На трёх DGX Spark сравнили одинаковые промпты примерно на 6 400 входных токенов. Каждый запрос дал 128 выходных токенов без попаданий в кеш промпта. Скорости указаны в токенах в секунду в порядке обработки промпта (PP) и генерации (TG). Исходный и обновлённый штатные профили использовали MTP для GLM и DSpark для DeepSeek.

| Целевая модель | Исходно PP / TG | Штатный обновлённый PP / TG | DFly2 PP / TG | К исходному PP / TG | К обновлённому PP / TG |
| --- | ---: | ---: | ---: | ---: | ---: |
| GLM Q6_K | 263,41 / 11,87 | 289,17 / 13,16 | 348,35 / 13,31 | +32,25% / +12,12% | +20,46% / +1,12% |
| DeepSeek UD-Q2_K_XL | 349,10 / 17,51 | 366,62 / 20,61 | 413,92 / 18,20 | +18,57% / +3,95% | +12,90% / −11,67% |

На этих промптах генерация DeepSeek с DFly2 была на 11,67% медленнее обновлённого DSpark. Замеры сравнивают конфигурации запуска целиком, а производительность DFly2 зависит от нагрузки и настроек. В отдельных прогонах обе модели обработали минимум миллион входных токенов на Zoo `2026.11.12` с драфтером на `RPC1`. Таблица содержит замеры итоговых профилей на Zoo `2026.11.13`. [Отчёт о замерах](dfly2-benchmarks-2026-11-30.ru.md) · [Данные замеров](dfly2-benchmarks-2026-11-30.json)
