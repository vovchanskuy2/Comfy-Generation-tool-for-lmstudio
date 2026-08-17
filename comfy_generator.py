import json
import uuid
import time
import random
from pathlib import Path
import requests

BASE_DIR = Path(__file__).parent
COMFY_URL = "http://127.0.0.1:8188"

print("COMFY GENERATOR LOADED")

NEGATIVE_PRESETS = {
    "people":    "bad anatomy, worst quality, low quality, blurry, extra fingers, deformed face",
    "buildings": "bad architecture, distorted perspective, low quality, blurry, messy geometry",
    "general":   "worst quality, low quality, blurry, artifacts",
}


def check_comfy_alive() -> tuple[bool, str]:
    try:
        r = requests.get(f"{COMFY_URL}/system_stats", timeout=5)
        r.raise_for_status()
        return True, "OK"
    except requests.exceptions.ConnectionError:
        return False, f"ComfyUI недоступен на {COMFY_URL}"
    except Exception as e:
        return False, f"ComfyUI health check failed: {e}"


def _fix_json_control_chars(content: str) -> str:
    """Чинит буквальные \\n/\\r/\\t внутри JSON-строк (невалидный, но встречающийся формат)."""
    result = []
    in_string = False
    i = 0
    while i < len(content):
        ch = content[i]
        if ch == '\\' and in_string:
            result.append(ch)
            i += 1
            if i < len(content):
                result.append(content[i])
                i += 1
            continue
        if ch == '"':
            in_string = not in_string
            result.append(ch)
            i += 1
            continue
        if in_string:
            if ch == '\n':
                result.append('\\n')
            elif ch == '\r':
                result.append('\\r')
            elif ch == '\t':
                result.append('\\t')
            else:
                result.append(ch)
        else:
            result.append(ch)
        i += 1
    return ''.join(result)


def load_workflow(name: str) -> dict:
    candidates = [
        BASE_DIR / "workflows" / f"{name}.json",
        BASE_DIR / f"{name}.json",
    ]
    for path in candidates:
        if not path.exists():
            continue
        print(f"LOADING WORKFLOW: {path}")
        raw = path.read_text(encoding="utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return json.loads(_fix_json_control_chars(raw))
    raise FileNotFoundError(
        f"Workflow '{name}.json' not found. Searched: {[str(p) for p in candidates]}"
    )


def inject_prompts(workflow: dict, workflow_type: str, user_prompt: str):
    for node in workflow.values():
        if node.get("class_type") != "CLIPTextEncode":
            continue
        text = node.get("inputs", {}).get("text", "")
        if "low quality" in text.lower() or "worst quality" in text.lower():
            node["inputs"]["text"] = NEGATIVE_PRESETS.get(workflow_type, "")
        else:
            node["inputs"]["text"] = user_prompt


def randomize_seeds(workflow: dict):
    for node in workflow.values():
        if node.get("class_type") in ("KSampler", "KSamplerAdvanced"):
            node["inputs"]["seed"] = random.randint(0, 2 ** 32 - 1)


def set_image_size(workflow: dict, width: int, height: int):
    for node in workflow.values():
        if node.get("class_type") == "EmptyLatentImage":
            node["inputs"]["width"] = width
            node["inputs"]["height"] = height
            break


def upload_image_to_comfy(image_url: str) -> str:
    """
    Скачивает картинку по URL и загружает в ComfyUI через /upload/image.
    Возвращает имя файла для ноды LoadImage.
    """
    print(f"Downloading reference: {image_url}")
    r = requests.get(image_url, timeout=30)
    r.raise_for_status()

    filename = f"ref_{uuid.uuid4().hex[:10]}.png"
    files = {"image": (filename, r.content, "image/png")}
    data  = {"overwrite": "true"}

    upload = requests.post(f"{COMFY_URL}/upload/image", files=files, data=data, timeout=30)
    upload.raise_for_status()

    uploaded_name = upload.json().get("name", filename)
    print(f"Uploaded as: {uploaded_name}")
    return uploaded_name


def run_comfy(workflow: dict, timeout: int = 240) -> str:
    """
    Отправляет воркфлоу, ждёт результата.
    Возвращает ПОЛНЫЙ URL файла — тип (output/temp) берётся из ответа ComfyUI,
    а не подставляется вслепую. Это важно для temp-файлов.
    """
    payload = {
        "prompt":    workflow,
        "client_id": str(uuid.uuid4()),
    }

    r = requests.post(f"{COMFY_URL}/prompt", json=payload, timeout=30)
    r.raise_for_status()
    resp = r.json()

    if "error" in resp:
        raise RuntimeError(f"ComfyUI отклонил воркфлоу: {resp['error'].get('message', resp['error'])}")

    if resp.get("node_errors"):
        msgs = [f"  нода {nid}: {info.get('errors', info)}" for nid, info in resp["node_errors"].items()]
        raise RuntimeError("Ошибки нод:\n" + "\n".join(msgs))

    prompt_id = resp["prompt_id"]
    print(f"Prompt queued: {prompt_id}")
    start = time.time()

    while True:
        elapsed = time.time() - start
        if elapsed > timeout:
            raise TimeoutError(f"Таймаут {timeout}с (prompt_id={prompt_id})")

        history = requests.get(f"{COMFY_URL}/history/{prompt_id}", timeout=30).json()

        if prompt_id in history:
            entry = history[prompt_id]

            status = entry.get("status", {})
            if status.get("status_str") == "error":
                error_detail = ""
                for msg_type, msg_data in reversed(status.get("messages", [])):
                    if msg_type == "execution_error":
                        error_detail = (
                            f"нода {msg_data.get('node_id')} "
                            f"({msg_data.get('node_type')}): "
                            f"{msg_data.get('exception_message', 'unknown')}"
                        )
                        break
                raise RuntimeError(f"ComfyUI выполнение упало: {error_detail or status}")

            outputs = entry.get("outputs", {})
            for node_output in outputs.values():
                for key, value in node_output.items():
                    if isinstance(value, list) and value:
                        item = value[-1]
                        if isinstance(item, dict) and "filename" in item:
                            filename  = item["filename"]
                            # Берём type и subfolder из ответа ComfyUI — не угадываем
                            file_type = item.get("type", "output")
                            subfolder = item.get("subfolder", "")
                            url = (
                                f"{COMFY_URL}/view"
                                f"?filename={filename}"
                                f"&type={file_type}"
                                f"&subfolder={subfolder}"
                            )
                            print(f"Output [{key}]: {url} ({elapsed:.1f}s)")
                            return url

        time.sleep(1.5)


def classify_workflow(prompt: str) -> tuple[str, str]:
    p = prompt.lower()
    if any(x in p for x in ["3d", "3д", "model", "mesh", "asset", "модель"]):
        return "3d_simple", "512x512"
    if any(x in p for x in ["girl", "boy", "woman", "man", "person", "portrait",
                              "face", "character", "персонаж", "девушка", "парень",
                              "человек", "лицо"]):
        return "people", "512x768"
    if any(x in p for x in ["building", "city", "street", "house", "interior",
                              "architecture", "здание", "город", "улица", "дом",
                              "интерьер", "архитектура"]):
        return "buildings", "768x512"
    return "general", "512x512"


def generate_image(
    prompt: str,
    workflow_type: str = None,
    size: str = None,
    retries: int = 2,
) -> str:
    prompt = clean_text(prompt)

    alive, reason = check_comfy_alive()
    if not alive:
        return f"ERROR: {reason}"

    if workflow_type is None:
        workflow_type, default_size = classify_workflow(prompt)
        if size is None:
            size = default_size

    SIZE_MAP = {
        "512x512": (512, 512),
        "512x768": (512, 768),
        "768x512": (768, 512),
    }
    width, height = SIZE_MAP.get(size or "512x512", (512, 512))

    last_error = "unknown"
    for attempt in range(1, retries + 1):
        try:
            workflow = load_workflow(workflow_type)
            randomize_seeds(workflow)
            set_image_size(workflow, width, height)
            inject_prompts(workflow, workflow_type, prompt)

            url = run_comfy(workflow)
            print(f"Image ready: {url}")
            return url

        except Exception as e:
            last_error = str(e)
            print(f"Attempt {attempt}/{retries} failed: {last_error}")

    return f"ERROR: 2D generation failed — {last_error}"


def generate_3d(reference_image_url: str) -> str:
    """
    Загружает референс в ComfyUI и запускает Hunyuan3D воркфлоу.
    Возвращает URL GLB-файла.
    """
    workflow = load_workflow("3d_simple")
    randomize_seeds(workflow)

    # upload_image_to_comfy скачает картинку по URL (включая type=temp)
    # и загрузит её через /upload/image — ComfyUI вернёт имя файла в input/
    local_filename = upload_image_to_comfy(reference_image_url)

    if "26" not in workflow:
        raise RuntimeError("Нода '26' (LoadImage) не найдена в 3d_simple.json")
    workflow["26"]["inputs"]["image"] = local_filename

    # Hunyuan3D медленный — 8 минут
    url = run_comfy(workflow, timeout=480)
    print(f"3D model ready: {url}")
    return url


def generate_asset(
    prompt: str,
    workflow_type: str = None,
    size: str = None,
) -> str:
    print(f"\n=== ASSET REQUEST ===")
    print(f"Prompt:        {prompt}")
    print(f"workflow_type: {workflow_type} | size: {size}")

    if workflow_type is None:
        workflow_type, auto_size = classify_workflow(prompt)
        if size is None:
            size = auto_size
        print(f"Auto-classified → type={workflow_type}, size={size}")

    if workflow_type == "3d_simple":
        print("Step 1/2: generating reference image...")
        ref_url = generate_image(clean_text(prompt), "general", "512x512")

        if ref_url.startswith("ERROR"):
            return ref_url

        print("Step 2/2: generating 3D model...")
        try:
            glb_url = generate_3d(ref_url)
            return (
                f"Reference image: {ref_url}\n"
                f"3D model (.glb): {glb_url}"
            )
        except Exception as e:
            return (
                f"Reference image: {ref_url}\n"
                f"ERROR: 3D generation failed — {e}"
            )

    return generate_image(clean_text(prompt), workflow_type, size)


def clean_text(text: str) -> str:
    if not text:
        return ""
    return text.replace("\n", " ").replace("\r", " ").replace("\t", " ").strip()