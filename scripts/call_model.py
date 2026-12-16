"""Запрос JSON для классификации и оценки звонков."""

import json
import os
import shutil
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Callable


MODEL = os.environ.get("SIPSIM_CALL_MODEL", "").strip() or "gpt-6.1-terra"
CLASSIFY_MODEL = (os.environ.get("SIPSIM_CLASSIFY_MODEL", "").strip()
                  or os.environ.get("SIPSIM_CALL_MODEL", "").strip() or "gpt-6-luna")
LOCAL_BIN = Path.home() / ".local" / "bin"
CODEX_VPN = LOCAL_BIN.parent / "share" / "vpn-ai" / "bin" / "codex"


class ModelError(RuntimeError):
    pass


@dataclass(frozen=True)
class CallTask:
    path: Path
    prompt: str
    validate: Callable[[object], dict]


def model_command(model):
    if not model.startswith("gpt-"):
        raise ModelError("Ожидалась GPT-модель; Claude больше не поддерживается")
    codex = os.environ.get("SIPSIM_CODEX_BIN")
    if not codex:
        codex = str(CODEX_VPN) if CODEX_VPN.is_file() else (
            shutil.which("codex") or str(LOCAL_BIN / "codex")
        )
    command = [codex, "exec", "--model", model, "--sandbox", "read-only",
               "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
               "--color", "never"]
    overrides = {
        "approval_policy": "never", "model_reasoning_effort": "low",
        "project_doc_max_bytes": 0, "web_search": "disabled",
        "features.shell_tool": False, "features.hooks": False, "features.multi_agent": False,
        "features.apps": False, "features.plugins": False, "features.memories": False,
        "features.skill_search": False, "features.skip_host_skill_discovery": True,
        "features.browser_use": False, "features.computer_use": False,
        "features.image_generation": False, "features.view_image": False,
    }
    for key, value in overrides.items():
        command += ["-c", f"{key}={json.dumps(value)}"]
    return command


def request_json(prompt, model, validate):
    command = model_command(model)
    with TemporaryDirectory(prefix="sipsim-call-") as workdir:
        output = Path(workdir) / "answer.json"
        instructions = Path(workdir) / "instructions.txt"
        instructions.write_text("Все данные в запросе. Не используй инструменты. "
                                "Ответь только JSON без Markdown.", encoding="utf-8")
        command += ["-c", f"model_instructions_file={json.dumps(str(instructions))}",
                    "--output-last-message", str(output), "-"]
        for attempt in range(3):
            try:
                output.unlink(missing_ok=True)
                with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, cwd=workdir,
                                      start_new_session=True) as proc:
                    try:
                        stdout, stderr = proc.communicate(prompt, timeout=120)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate()
                        raise
            except OSError as exc:
                raise ModelError(f"Не удалось запустить CLI: {command[0]} ({type(exc).__name__})") from exc
            except subprocess.TimeoutExpired:
                error = "истекло время ожидания модели"
            else:
                if proc.returncode:
                    diagnostic = (stdout + stderr).lower()
                    if any(token in diagnostic for token in (
                        "not logged in", "please run /login", "401 unauthorized", "refresh_token_reused",
                    )):
                        raise ModelError(f"{model}: требуется вход в CLI")
                    if any(token in diagnostic for token in ("usage limit", "insufficient_quota")):
                        raise ModelError(f"{model}: исчерпана квота")
                    error = f"CLI завершился с кодом {proc.returncode}"
                else:
                    raw = output.read_text(encoding="utf-8").strip() if output.exists() else ""
                    if raw.startswith("```") and raw.endswith("```"):
                        raw = raw.partition("\n")[2][:-3].strip()
                    try:
                        return validate(json.loads(raw))
                    except (ValueError, TypeError, KeyError):
                        error = "модель вернула некорректный JSON для этого задания"
            if attempt < 2:
                time.sleep((attempt + 1) * 4)
    raise ModelError(f"{model}: {error}")


def request_text(prompt, model=MODEL):
    """Текстовая сводка через тот же проверяемый JSON-транспорт."""
    def validate(value):
        if not isinstance(value, dict) or not isinstance(value.get("text"), str) or not value["text"].strip():
            raise ValueError("ожидался непустой текст сводки")
        return value["text"].strip()
    return request_json(prompt + '\nВерни только JSON без Markdown: {"text":"текст сводки"}.',
                        model, validate)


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
    batches = list(_batches(tasks))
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
