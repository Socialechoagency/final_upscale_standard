import os
import json
import time
import uuid
import shutil
import urllib.request
import subprocess
from pathlib import Path

import runpod
from runpod.serverless.utils import rp_upload


COMFY_ROOT = Path("/ComfyUI")
COMFY_INPUT = COMFY_ROOT / "input"
COMFY_OUTPUT = COMFY_ROOT / "output"
WORKFLOW_PATH = Path(_file_).parent / "workflow" / "upscale.json"

COMFY_HOST = os.getenv("COMFY_HOST", "127.0.0.1")
COMFY_PORT = int(os.getenv("COMFY_PORT", "8188"))
COMFY_BASE = f"http://{COMFY_HOST}:{COMFY_PORT}"

COMFY_START_TIMEOUT_SEC = int(os.getenv("COMFY_START_TIMEOUT_SEC", "600"))
COMFY_POLL_SEC = float(os.getenv("COMFY_POLL_SEC", "1.0"))

# Wichtig: In deinem Workflow ist Node "1" = VHS_LoadVideo und hat inputs.video="_video_"
LOADVIDEO_NODE_ID = "1"
VIDEO_INPUT_KEY = "video"  # so heißt es in VHS_LoadVideo
VIDEO_PLACEHOLDER = "_video_"


_comfy_proc = None


def _log(msg: str):
    print(msg, flush=True)


def _ensure_dirs():
    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    COMFY_OUTPUT.mkdir(parents=True, exist_ok=True)


def _start_comfyui_once():
    """
    Startet ComfyUI einmal pro Container, wenn es noch nicht läuft.
    """
    global _comfy_proc
    if _comfy_proc is not None and _comfy_proc.poll() is None:
        return

    _log("Starting ComfyUI...")
    # --disable-auto-launch verhindert UI Browser Popups
    # --listen 0.0.0.0 ist ok, intern nutzen wir 127.0.0.1
    cmd = [
        "python3",
        str(COMFY_ROOT / "main.py"),
        "--listen",
        "0.0.0.0",
        "--port",
        str(COMFY_PORT),
        "--disable-auto-launch",
    ]
    _comfy_proc = subprocess.Popen(cmd, cwd=str(COMFY_ROOT))


def _wait_for_comfyui():
    """
    Wartet bis ComfyUI API erreichbar ist.
    """
    import urllib.error

    deadline = time.time() + COMFY_START_TIMEOUT_SEC
    attempt = 0

    while time.time() < deadline:
        attempt += 1
        try:
            # /system_stats existiert bei ComfyUI und ist ein guter "ready check"
            with urllib.request.urlopen(f"{COMFY_BASE}/system_stats", timeout=3) as r:
                if r.status == 200:
                    _log("✅ ComfyUI is ready!")
                    return
        except Exception:
            pass

        if attempt % 10 == 0:
            _log(f"Waiting for ComfyUI... ({attempt}/{int(COMFY_START_TIMEOUT_SEC/COMFY_POLL_SEC)})")
        time.sleep(COMFY_POLL_SEC)

    raise RuntimeError("ComfyUI did not start in time.")


def _download_video_to_input(video_url: str, target_name: str) -> Path:
    """
    Lädt die Video-URL in /ComfyUI/input/<target_name>
    """
    _ensure_dirs()
    target_path = COMFY_INPUT / target_name

    _log(f"Downloading video to: {target_path}")
    req = urllib.request.Request(
        video_url,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp, open(target_path, "wb") as f:
        shutil.copyfileobj(resp, f)

    if not target_path.exists() or target_path.stat().st_size == 0:
        raise RuntimeError("Downloaded video is empty or missing.")

    return target_path


def _load_workflow() -> dict:
    if not WORKFLOW_PATH.exists():
        raise FileNotFoundError(f"Workflow not found: {WORKFLOW_PATH}")

    with open(WORKFLOW_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def _queue_prompt(prompt: dict) -> str:
    """
    POST /prompt -> returns prompt_id
    """
    import urllib.error

    payload = {"prompt": prompt, "client_id": str(uuid.uuid4())}
    body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        f"{COMFY_BASE}/prompt",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read().decode("utf-8"))

    prompt_id = out.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"No prompt_id returned: {out}")

    return prompt_id


def _get_history(prompt_id: str) -> dict:
    req = urllib.request.Request(f"{COMFY_BASE}/history/{prompt_id}", method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _find_latest_output_video(prefix: str) -> Path:
    """
    VHS_VideoCombine schreibt typischerweise nach /ComfyUI/output/<prefix>_....(mp4/webm)
    Wir suchen das neueste File, das mit prefix beginnt.
    """
    if not COMFY_OUTPUT.exists():
        raise RuntimeError("ComfyUI output folder missing.")

    candidates = []
    for p in COMFY_OUTPUT.glob(f"{prefix}*"):
        if p.is_file() and p.suffix.lower() in {".mp4", ".webm", ".mov", ".mkv"}:
            candidates.append(p)

    if not candidates:
        raise RuntimeError("No output video found in /ComfyUI/output.")

    candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return candidates[0]


def handler(job):
    """
    RunPod job input (Minimal):
    {
      "task_type": "upscale",
      "video_url": "https://.../input.mp4"
    }
    """
    _log("Received job.")
    inp = job.get("input", {}) if isinstance(job, dict) else {}
    task_type = inp.get("task_type", "upscale")
    video_url = inp.get("video_url")

    if task_type != "upscale":
        return {"error": f"Unsupported task_type: {task_type}. Only 'upscale' is supported."}

    if not video_url:
        return {"error": "Missing 'video_url' in input."}

    # 1) ComfyUI starten + warten
    _start_comfyui_once()
    _wait_for_comfyui()

    # 2) Video downloaden nach /ComfyUI/input
    #    -> Name muss im Workflow an Node 1 inputs.video übergeben werden
    input_filename = "input_video.mp4"
    _download_video_to_input(video_url, input_filename)

    # 3) Workflow laden + Placeholder ersetzen + Prefix einzigartig machen
    prompt = _load_workflow()

    # Safety checks
    if LOADVIDEO_NODE_ID not in prompt:
        return {"error": f"Workflow missing node '{LOADVIDEO_NODE_ID}' (VHS_LoadVideo)."}

    node1_inputs = prompt[LOADVIDEO_NODE_ID].get("inputs", {})
    # In deinem Workflow steht "_video_" als placeholder.
    # Wir setzen jetzt den echten Dateinamen rein:
    if node1_inputs.get(VIDEO_INPUT_KEY) == VIDEO_PLACEHOLDER or True:
        node1_inputs[VIDEO_INPUT_KEY] = input_filename
        prompt[LOADVIDEO_NODE_ID]["inputs"] = node1_inputs

    # Node "2" ist bei dir VHS_VideoCombine und hat filename_prefix="testupscale"
    # Wir machen den prefix pro Job einzigartig, damit wir das Output sicher finden.
    unique_prefix = f"up_{uuid.uuid4().hex[:10]}"
    if "2" in prompt and "inputs" in prompt["2"]:
        prompt["2"]["inputs"]["filename_prefix"] = unique_prefix

    # 4) Prompt queuen und auf Ergebnis warten (poll history)
    prompt_id = _queue_prompt(prompt)
    _log(f"Queued prompt_id: {prompt_id}")

    # Poll: solange bis history output da ist oder Fehler
    deadline = time.time() + 1800  # 30 Minuten max (Video kann dauern)
    last_err = None

    while time.time() < deadline:
        try:
            hist = _get_history(prompt_id)
            if prompt_id in hist:
                # Wenn ComfyUI fertig ist, steht in history["outputs"] was drin
                outputs = hist[prompt_id].get("outputs", {})
                # Sobald outputs existieren, ist der Run meist durch
                if outputs:
                    break
        except Exception as e:
            last_err = str(e)

        time.sleep(1.0)

    # 5) Output-Video finden
    try:
        out_path = _find_latest_output_video(unique_prefix)
    except Exception as e:
        return {"error": f"Could not locate output video. {e}", "prompt_id": prompt_id, "last_err": last_err}

    _log(f"Output video: {out_path}")

    # 6) Upload zu RunPod Storage (liefert URL)
    upload_res = rp_upload.upload_file(str(out_path))
    # upload_res enthält normalerweise url / output
    return {
        "status": "ok",
        "prompt_id": prompt_id,
        "output": upload_res,
        "output_filename": out_path.name,
    }


runpod.serverless.start({"handler": handler})
