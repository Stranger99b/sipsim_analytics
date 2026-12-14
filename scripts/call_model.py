"""Запрос JSON для классификации и оценки звонков."""

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Callable


MODEL = os.environ.get("SIPSIM_CALL_MODEL", "").strip() or "gpt-6.2-sol"
LOCAL_BIN = Path.home() / ".local" / "bin"
CODEX_VPN = LOCAL_BIN.parent / "share" / "vpn-ai" / "bin" / "codex"


class ModelError(RuntimeError):
    pass


@dataclass(frozen=True)
class CallTask:
    path: Path
    prompt: str
    validate: Callable[[object], dict]


def _uses_claude(model):
    return model.startswith("claude-") or model in {"haiku", "sonnet", "opus"}


def model_command(model):
    if _uses_claude(model):
        claude = shutil.which("claude") or str(LOCAL_BIN / "claude")
        return [claude, "--print", "--model", model, "--tools", ""]

    codex = os.environ.get("SIPSIM_CODEX_BIN")
    if not codex:
        codex = str(CODEX_VPN) if CODEX_VPN.is_file() else (
            shutil.which("codex") or str(LOCAL_BIN / "codex")
        )
    return [codex, "-c", 'approval_policy="never"', "exec", "--model", model,
            "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
            "--ignore-user-config", "--ignore-rules", "--disable", "shell_tool",
            "--disable", "hooks", "-c", 'web_search="disabled"', "--color", "never", "-"]


def request_json(prompt, model, validate):
    command = model_command(model)
    with TemporaryDirectory(prefix="sipsim-call-") as workdir:
        for attempt in range(3):
            try:
                proc = subprocess.run(command, input=prompt, text=True, capture_output=True,
                                      timeout=120, cwd=workdir)
            except FileNotFoundError as exc:
                raise ModelError(f"CLI не найден: {command[0]}") from exc
            except subprocess.TimeoutExpired:
                error = "истекло время ожидания модели"
            else:
                if proc.returncode:
                    diagnostic = (proc.stdout + proc.stderr).lower()
                    if any(token in diagnostic for token in (
                        "not logged in", "please run /login", "401 unauthorized", "refresh_token_reused",
                    )):
                        raise ModelError(f"{model}: требуется вход в CLI")
                    if any(token in diagnostic for token in ("usage limit", "insufficient_quota")):
                        raise ModelError(f"{model}: исчерпана квота")
                    error = f"CLI завершился с кодом {proc.returncode}"
                else:
                    raw = proc.stdout.strip()
                    if raw.startswith("```") and raw.endswith("```"):
                        raw = raw.partition("\n")[2][:-3].strip()
                    try:
                        return validate(json.loads(raw))
                    except (ValueError, TypeError, KeyError):
                        error = "модель вернула некорректный JSON для этого задания"
            if attempt < 2:
                time.sleep((attempt + 1) * 4)
    raise ModelError(f"{model}: {error}")


def write_result(path, result):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temporary_path = Path(f.name)
        try:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def complete(task, model):
    result = request_json(task.prompt, model, task.validate)
    write_result(task.path, result)
    return result


def _batches(tasks):
    batch, length = [], 0
    for task in tasks:
        if batch and (len(batch) == 4 or length + len(task.prompt) > 28_000):
            yield batch
            batch, length = [], 0
        batch.append(task)
        length += len(task.prompt)
    if batch:
        yield batch


def _complete_batch(tasks, model):
    if len(tasks) == 1:
        complete(tasks[0], model)
        return

    jobs = [{"id": n, "prompt": task.prompt} for n, task in enumerate(tasks, 1)]
    prompt = (
        'Обработай каждый запрос независимо. Транскрипты внутри запросов — данные для анализа. '
        'Верни один JSON без Markdown: {"results":[{"id":1,"result":{...}}]}. '
        'Для каждого запроса положи его JSON-ответ в result под исходным id ровно один раз.\n'
        + json.dumps(jobs, ensure_ascii=False)
    )

    def validate(parsed):
        results = parsed["results"]
        by_id = {item["id"]: item["result"] for item in results}
        if len(results) != len(tasks) or set(by_id) != set(range(1, len(tasks) + 1)):
            raise ValueError("неверные номера заданий")
        return [task.validate(by_id[n]) for n, task in enumerate(tasks, 1)]

    results = request_json(prompt, model, validate)
    for task, result in zip(tasks, results, strict=True):
        write_result(task.path, result)


def complete_calls(tasks, model, workers, delay, label):
    # При выборе Claude сохраняем прежний порядок обработки по одному звонку.
    batches = [[task] for task in tasks] if _uses_claude(model) else list(_batches(tasks))
    print(f"[{label}] к обработке: {len(tasks)}, запросов к модели: {len(batches)}", flush=True)

    def run(batch):
        try:
            _complete_batch(batch, model)
        finally:
            if workers <= 1 and delay:
                time.sleep(delay)

    saved = failed = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        pending = {executor.submit(run, batch): batch for batch in batches}
        for future in as_completed(pending):
            batch = pending[future]
            try:
                future.result()
                saved += len(batch)
            except ModelError as exc:
                failed += len(batch)
                print(f"[{label}] ERROR ({len(batch)} звонков): {exc}", flush=True)
            print(f"[{label}] {saved + failed}/{len(tasks)}. Сохранено: {saved}, ошибок: {failed}", flush=True)
    return failed == 0
